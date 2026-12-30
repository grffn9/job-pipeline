"""apply.build: one job's packet, end to end, with a fake agent and a canned posting.

Nothing here runs an LLM CLI, reads the network or touches the real database, resume or
prompts: the agent is a FakeRunner, the posting is a canned Posting, and everything lives in
tmp_path.
"""

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import stat
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pytest

from job_pipeline import agent, apply, cli, codex_agent, gemini_agent, posting, ui
from job_pipeline import progress as progress_module
from job_pipeline.agent import AgentSpec, RunResult
from job_pipeline.agent_spend import AgentSpend
from job_pipeline.ai_usage import Ledger
from job_pipeline.db import DBError, JobDB, started
from job_pipeline.forms import Field
from job_pipeline.models import Job
from job_pipeline.onboarding import Onboarding
from job_pipeline.posting import Posting
from job_pipeline.prefs import Prefs

POSTING = " ".join(["Ship agents to enterprise customers with Python and LLMs."] * 8)
BAN = "Applicants must not use AI tools to write their resume."
RESUME = "1_Acme_MLEngineer_Resume.docx"
RESUME_FORM = [Field("Resume/CV", "file", True, "resume")]
LETTER_FORM = [*RESUME_FORM, Field("Cover Letter", "file", True, "cover_letter")]
OPTIONAL_LETTER_FORM = [*RESUME_FORM, Field("Cover Letter", "file", False, "cover_letter")]
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
SAVE_RE = re.compile(r"Save the result as exactly `([^`]+)`")
DRAFTS = {"answers": [{"number": 1, "answer": "Acme ships the agents I want to build."}]}
CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" ContentType="application/'
    'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
)
RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Target="word/document.xml" Type="http://schemas.openxmlformats.org/'
    'officeDocument/2006/relationships/officeDocument"/></Relationships>'
)


def write_docx(path: Path, paragraphs) -> Path:
    """A minimal valid .docx: content types, the package relationships and a
    word/document.xml holding the paragraphs."""
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", RELS)
        z.writestr(
            "word/document.xml",
            f'<?xml version="1.0"?><w:document {W}><w:body>{body}</w:body></w:document>',
        )
    return path


@dataclass
class Run:
    """What one fake agent run does: save the file the run note asks for (or not), and reply."""

    paragraphs: tuple[str, ...] = ("Jane Doe", "Built agents at Acme.")
    save: bool = True
    nested: bool = False  # under applications/<name>/, as the user's own prompt saves it
    broken: bool = False  # not a Word file
    reply: str = "Done."
    err: str = ""
    returncode: int = 0
    timed_out: bool = False
    during: object = None  # called while the agent "runs"
    answers: object = None  # a questions run's answers file: JSON-able, or raw text


@dataclass
class FakeRunner:
    """Plays apply.Runner: each call takes the next Run (a default one when none are left)."""

    runs: list[Run] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)  # the full prompt of each run
    lines: list[str] = field(default_factory=list)  # interactive opening lines
    calls: list[tuple] = field(default_factory=list)  # (mode, spec, cwd, timeout)
    logs: list[Path] = field(default_factory=list)  # each headless run's log folder

    def _do(self, prompt: str, cwd: Path) -> Run:
        run = self.runs.pop(0) if self.runs else Run()
        self.prompts.append(prompt)
        if run.during:
            run.during()
        if run.save:
            output = SAVE_RE.search(prompt).group(1)
            where = cwd / "applications" / cwd.name if run.nested else cwd
            path = where / output
            if output.endswith(".json"):  # a questions run's answers file
                answers = DRAFTS if run.answers is None else run.answers
                path.parent.mkdir(parents=True, exist_ok=True)
                text = answers if isinstance(answers, str) else json.dumps(answers)
                path.write_text(text, encoding="utf-8")
            elif run.broken:
                where.mkdir(parents=True, exist_ok=True)
                path.write_text("not a docx", encoding="utf-8")
            else:
                write_docx(path, run.paragraphs)
        return run

    def headless(self, spec, prompt, cwd, log_dir, timeout):
        self.calls.append(("headless", spec, cwd, timeout))
        self.logs.append(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)  # as agent.run_headless does
        (log_dir / "prompt.md").write_text(prompt, encoding="utf-8", newline="")
        run = self._do(prompt, cwd)
        (log_dir / "agent.err.log").write_text(run.err, encoding="utf-8")
        return RunResult(run.returncode, run.timed_out, run.reply, run.err)

    def interactive(self, spec, line, cwd):
        self.calls.append(("interactive", spec, cwd, None))
        self.lines.append(line)
        prompt = (cwd / ".work" / "prompt.md").read_text(encoding="utf-8")
        return self._do(prompt, cwd).returncode


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A job database with one new job, resume sources, an applications folder and a canned
    posting (set env.posting to change what posting.read returns)."""
    db_path = tmp_path / "jobs.db"
    with JobDB(db_path) as db:
        db.add(
            [Job("Acme", "ML Engineer, Agents", "https://acme/jobs/1", category="ML Engineer",
                 source="greenhouse", job_id="gh:1", materials=["Resume"])],
            "2026-11-14",
        )  # fmt: skip
    resume = tmp_path / "resume"
    resume.mkdir()
    (resume / "profile.md").write_text("Jane Doe, ML engineer.", encoding="utf-8")
    write_docx(resume / "template.docx", ["Jane Doe"])
    (resume / "~$template.docx").write_text("Word lock", encoding="utf-8")
    (resume / ".git").mkdir()
    (resume / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    ns = Env(
        tmp_path, db_path, resume, tmp_path / "apps", Posting(POSTING, RESUME_FORM, "describe")
    )
    reads = ns.reads
    monkeypatch.setattr(posting, "read", lambda row, entry: reads.append(entry) or ns.posting)
    monkeypatch.setattr(posting, "read_form", lambda row, entry: ns.posting.fields)
    return ns


@dataclass
class Env:
    tmp: Path
    db_path: Path
    resume: Path
    apps: Path
    posting: Posting
    reads: list = field(default_factory=list)

    def build(
        self,
        runner=None,
        job_id=1,
        prompts_dir=None,
        prefs=None,
        row=None,
        survey=None,
        person="",
        agent="claude",
        references=(),
        **opts,
    ):
        """Build job_id from its row as it is now, or from row: a snapshot read earlier."""
        runner = FakeRunner() if runner is None else runner
        with JobDB(self.db_path, create=False) as db:
            out = apply.build(
                db,
                row or db.get(job_id),
                {"source": "greenhouse", "board": "acme"},
                prefs=prefs or Prefs(),
                applications=self.apps,
                resume_dir=self.resume,
                survey=survey,
                person=person,
                references=references,
                prompts_dir=prompts_dir,
                opts=apply.Options(AgentSpec(agent), **opts),
                runner=runner,
                today=date(2026, 11, 20),
            )
        return out, runner

    def row(self, job_id=1):
        with JobDB(self.db_path, create=False) as db:
            return db.get(job_id)

    def folder(self, name="1_Acme_MLEngineer"):
        return self.apps / name


def tree(path: Path) -> dict[str, bytes]:
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def fetched(body: str, day: str = "2026-11-20") -> str:
    """job_description.md as job-pipeline writes it: header, the fetched marker, then the body."""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return (
        "# ML Engineer, Agents at Acme\n\nhttps://acme/jobs/1\n\n"
        f"<!-- job-pipeline: fetched {day} sha256={digest} -->\n\n{body}\n"
    )


def test_a_build_writes_the_packet_and_marks_the_job_ready(env):
    before = tree(env.resume)
    folder = env.folder()
    seen = []
    copied = Run(during=lambda: seen.append(sorted(p.name for p in (folder / "resume").iterdir())))
    out, runner = env.build(FakeRunner([copied]))
    assert seen == [["profile.md", "template.docx"]]  # no Word lock file, no .git
    assert (out.status, out.packet, out.message) == ("built", "1_Acme_MLEngineer", "")
    assert out.files == ["1_Acme_MLEngineer_Resume.docx"]
    assert (folder / "job_description.md").read_text(encoding="utf-8") == fetched(POSTING)
    assert apply.docx_text(folder / "1_Acme_MLEngineer_Resume.docx").startswith("Jane Doe")
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    assert notes.startswith("# ML Engineer, Agents at Acme\n")
    assert "https://acme/jobs/1" in notes and "1_Acme_MLEngineer_Resume.docx" in notes
    row = env.row()
    assert (row["status"], row["packet"]) == ("ready", "1_Acme_MLEngineer")
    assert not (folder / "resume").exists() and not (folder / ".work").exists()
    assert not (folder / ".lock").exists()
    assert tree(env.resume) == before
    assert (env.apps / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert [c[0] for c in runner.calls] == ["headless"]
    assert runner.calls[0][2] == folder and runner.calls[0][3] == 1800.0


def test_the_runner_gets_the_rendered_prompt_then_the_run_note(env):
    prompts_dir = env.tmp / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "tailor-resume.md").write_text(
        "---\nname: tailor-resume\n---\nTailor the resume for {{name}}.\n", encoding="utf-8"
    )
    out, runner = env.build(prompts_dir=prompts_dir)
    assert out.status == "built"
    note = apply.run_note("resume", output="1_Acme_MLEngineer_Resume.docx")
    assert runner.prompts == [f"Tailor the resume for 1_Acme_MLEngineer.\n\n{note}"]
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert str(prompts_dir / "tailor-resume.md") in notes and "bundled" not in notes


def crlf_prompts(env) -> Path:
    """A prompts folder whose resume prompt has Windows line endings, as one edited in
    Notepad or checked out with core.autocrlf=true has (and a lone old-Mac CR)."""
    prompts_dir = env.tmp / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "tailor-resume.md").write_bytes(
        b"---\r\nname: tailor-resume\r\n---\r\nTailor the resume\r\n\r\nfor {{name}}.\rThanks.\r\n"
    )
    return prompts_dir


CRLF_RENDERED = "Tailor the resume\n\nfor 1_Acme_MLEngineer.\nThanks."


def test_a_headless_agent_gets_lf_line_endings_from_a_crlf_prompt_file(env):
    out, runner = env.build(prompts_dir=crlf_prompts(env))
    assert out.status == "built", out.message
    note = apply.run_note("resume", output=RESUME)
    assert runner.prompts == [f"{CRLF_RENDERED}\n\n{note}"]


def test_an_interactive_agent_reads_lf_line_endings_from_a_crlf_prompt_file(env):
    # the bytes on disk, on every OS: a text-mode write would make them CRLF on Windows
    held = []
    run = Run(during=lambda: held.append((env.folder() / ".work" / "prompt.md").read_bytes()))
    out, _ = env.build(FakeRunner([run]), prompts_dir=crlf_prompts(env), interactive=True)
    assert out.status == "built", out.message
    note = apply.run_note("resume", output=RESUME, interactive=True)
    assert held == [f"{CRLF_RENDERED}\n\n{note}".encode()]


def test_bundled_prompts_are_used_without_a_prompts_folder(env):
    from job_pipeline import prompts

    out, runner = env.build(prompts_dir=None)
    assert out.status == "built"
    bundled = prompts.find("tailor-resume", None)
    assert bundled.bundled
    rendered = prompts.render(bundled, {"name": "1_Acme_MLEngineer"})
    assert runner.prompts[0].startswith(rendered.replace("\r\n", "\n"))  # a CRLF checkout too
    assert "\r" not in runner.prompts[0]
    assert "Application name: 1_Acme_MLEngineer" in runner.prompts[0]
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "tailor-resume (bundled" in notes


def test_a_cover_letter_is_written_when_the_form_requires_one(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, runner = env.build()
    letter = "1_Acme_MLEngineer_Cover_Letter.docx"
    assert out.status == "built"
    assert out.files == ["1_Acme_MLEngineer_Resume.docx", letter]
    assert (env.folder() / letter).is_file()
    assert len(runner.prompts) == 2
    assert runner.prompts[1].startswith("You are an experienced recruiter and career coach")
    assert "The resume being sent is `1_Acme_MLEngineer_Resume.docx`" in runner.prompts[1]
    assert f"Save the result as exactly `{letter}`" in runner.prompts[1]
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "- Cover letter: written (required)" in notes and "cover-letter (bundled" in notes


@pytest.mark.parametrize(
    ("form", "optional_letters", "letter", "status"),
    [
        (OPTIONAL_LETTER_FORM, False, False, "optional and not written (use --optional-letters)"),
        (OPTIONAL_LETTER_FORM, True, True, "written (optional)"),
        (RESUME_FORM, True, False, "not needed"),
    ],
)
def test_an_optional_letter_is_written_only_when_asked(env, form, optional_letters, letter, status):
    env.posting = Posting(POSTING, form, "describe")
    out, runner = env.build(optional_letters=optional_letters)
    assert out.status == "built"
    assert len(runner.prompts) == (2 if letter else 1)
    assert (env.folder() / "1_Acme_MLEngineer_Cover_Letter.docx").exists() is letter
    assert f"- Cover letter: {status}" in (env.folder() / "notes.md").read_text(encoding="utf-8")


def test_without_a_form_the_stored_materials_decide_the_letter(env):
    with JobDB(env.db_path) as db:
        db.conn.execute("UPDATE jobs SET materials = 'Resume, Cover Letter' WHERE id = 1")
        db.conn.commit()
    env.posting = Posting(POSTING, None, "page")
    out, runner = env.build()
    assert out.status == "built" and len(runner.prompts) == 2


def test_a_stale_docx_from_an_earlier_attempt_is_moved_aside_not_accepted(env):
    folder = env.folder()
    stale = write_docx(folder / "1_Acme_MLEngineer_Resume.docx", ["Old attempt"])
    (folder / "notes.md").write_text("old notes", encoding="utf-8")
    out, runner = env.build(FakeRunner([Run(save=False)]))
    assert out.status == "failed"
    assert out.message == "the agent didn't save 1_Acme_MLEngineer_Resume.docx"
    assert env.row()["status"] == "new" and env.row()["packet"] == ""
    assert not stale.exists()
    old = folder / "old-1"
    assert apply.docx_text(old / "1_Acme_MLEngineer_Resume.docx") == "Old attempt"
    assert (old / "notes.md").read_text(encoding="utf-8") == "old notes"
    assert not (folder / "notes.md").exists()

    out, _ = env.build(FakeRunner([Run(save=False)]))  # nothing new to move: no old-2
    assert out.status == "failed" and not (folder / "old-2").exists()
    write_docx(folder / "1_Acme_MLEngineer_Resume.docx", ["Second attempt"])
    env.build(FakeRunner([Run(save=False)]))
    assert (folder / "old-2" / "1_Acme_MLEngineer_Resume.docx").is_file()


def test_an_old_file_the_agent_did_not_touch_this_run_is_rejected(env):
    folder = env.folder()

    def move_in_an_old_file():  # as `mv` keeps a file's time
        old = write_docx(folder / "applications" / "x" / RESUME, ["Old"])
        os.utime(old, (1_000_000_000, 1_000_000_000))  # saved long before this run

    out, _ = env.build(FakeRunner([Run(save=False, during=move_in_an_old_file)]))
    assert (out.status, out.message) == (
        "failed",
        "the agent didn't save 1_Acme_MLEngineer_Resume.docx",
    )
    assert (folder / "1_Acme_MLEngineer_Resume.docx").is_file()  # lifted, then judged too old


def test_a_nested_document_from_an_earlier_attempt_is_moved_aside_not_lifted(env):
    folder = env.folder()
    left = write_docx(folder / "applications" / folder.name / RESUME, ["Earlier attempt"])
    out, _ = env.build(FakeRunner([Run(save=False)]))  # a quick retry whose agent writes nothing
    assert (out.status, out.message) == ("failed", f"the agent didn't save {RESUME}")
    assert not left.exists() and not (folder / RESUME).exists()
    moved = folder / "old-1" / "applications" / folder.name / RESUME
    assert apply.docx_text(moved) == "Earlier attempt"
    assert env.row()["status"] == "new"


def test_a_failed_rebuild_puts_a_nested_folder_back_too(env):
    folder = env.folder()
    pdf = folder / "applications" / folder.name / "1_Acme_MLEngineer_Resume.pdf"

    def export_pdf():  # left behind: only .docx files are lifted
        pdf.parent.mkdir(parents=True)
        pdf.write_text("PDF", encoding="utf-8")

    out, _ = env.build(FakeRunner([Run(("First",), nested=True, during=export_pdf)]))
    assert out.status == "built" and pdf.read_text(encoding="utf-8") == "PDF"
    out, _ = env.build(FakeRunner([Run(broken=True)]), rebuild=True)
    assert out.status == "failed"
    assert pdf.read_text(encoding="utf-8") == "PDF" and apply.docx_text(folder / RESUME) == "First"
    assert not (folder / "old-1").exists()

    for attempt in ("Second", "Third"):  # failed rebuilds that leave a nested folder of their own

        def export_bad_pdf(attempt=attempt):
            pdf.parent.mkdir(parents=True)
            pdf.write_text(attempt, encoding="utf-8")

        out, _ = env.build(FakeRunner([Run(broken=True, during=export_bad_pdf)]), rebuild=True)
        assert (out.status, out.message) == ("failed", f"{RESUME} isn't a readable Word file")
        assert pdf.read_text(encoding="utf-8") == "PDF" and not (folder / "old-1").exists()
        failed = folder / ".work" / "applications" / folder.name / pdf.name
        assert failed.read_text(encoding="utf-8") == attempt  # this run's, for inspection


def test_a_file_that_is_not_a_word_document_fails_the_build(env):
    out, _ = env.build(FakeRunner([Run(broken=True)]))
    assert out.status == "failed"
    assert out.message == "1_Acme_MLEngineer_Resume.docx isn't a readable Word file"
    assert env.row()["status"] == "new"


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (Run(save=True, timed_out=True, returncode=None), "the resume run timed out after 30 min"),
        (
            Run(save=True, returncode=1, err="starting\nError: it broke\n\n"),
            "the agent exited with code 1: Error: it broke",
        ),
        (
            Run(save=True, returncode=1, err="Not logged in · Please run /login\n"),
            "the claude agent isn't signed in (Not logged in · Please run /login). Sign it in "
            "here, or on a server set CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`",
        ),
    ],
)
def test_a_timeout_or_an_agent_error_fails_and_keeps_the_folder(env, run, message):
    out, _ = env.build(FakeRunner([run]))
    folder = env.folder()
    assert out.status == "failed" and out.message.startswith(message)
    assert out.message.endswith(f"(logs in {folder / '.work' / 'resume'})")
    assert env.row()["status"] == "new"
    assert (folder / ".work" / "resume" / "agent.err.log").is_file()
    assert (folder / "resume").is_dir()
    assert (folder / "job_description.md").is_file() and not (folder / "notes.md").exists()


def test_each_headless_run_keeps_its_prompt_and_logs_in_its_own_folder(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    runner = FakeRunner([Run(err="resume run log"), Run(returncode=1, err="Error: letter broke")])
    out, _ = env.build(runner)
    work = env.folder() / ".work"
    assert runner.logs == [work / "resume", work / "letter"]
    assert out.message == (
        f"the agent exited with code 1: Error: letter broke (logs in {work / 'letter'})"
    )
    errs = {"resume": "resume run log", "letter": "Error: letter broke"}
    for i, (kind, err) in enumerate(errs.items()):
        assert (work / kind / "prompt.md").read_bytes() == runner.prompts[i].encode("utf-8")
        assert (work / kind / "agent.err.log").read_text(encoding="utf-8") == err


def test_an_agent_error_without_stderr_says_its_exit_code(env):
    out, _ = env.build(FakeRunner([Run(returncode=3, reply="")]), timeout=90.0)
    assert out.message.startswith("the agent exited with code 3 (logs in ")
    out, _ = env.build(FakeRunner([Run(returncode=1, reply="Credit balance is too low\n")]))
    assert out.message.startswith("the agent exited with code 1: Credit balance is too low (")
    out, _ = env.build(FakeRunner([Run(timed_out=True)]), timeout=90.0)
    assert out.message.startswith("the resume run timed out after 1.5 min")


def test_output_saved_under_applications_name_is_moved_up_and_accepted(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, _ = env.build(FakeRunner([Run(nested=True), Run(nested=True)]))
    folder = env.folder()
    assert out.status == "built", out.message
    assert (folder / "1_Acme_MLEngineer_Resume.docx").is_file()
    assert (folder / "1_Acme_MLEngineer_Cover_Letter.docx").is_file()
    assert not (folder / "applications").exists()  # emptied, so removed


def test_an_unreadable_posting_writes_a_stub_to_paste_into(env):
    env.posting = Posting("Apply on our site.", None, "page")
    out, runner = env.build()
    desc = env.folder() / "job_description.md"
    assert out.status == "failed"
    assert out.message == (
        f"couldn't read the posting: paste it into {desc} and run `job-pipeline apply 1` again"
    )
    assert desc.read_text(encoding="utf-8") == (
        "# ML Engineer, Agents at Acme\n\nhttps://acme/jobs/1\n\n"
        "<!-- job-pipeline: paste the posting below this line, then run `job-pipeline apply 1` "
        "again. -->\n"
    )
    assert runner.prompts == [] and env.row()["status"] == "new"

    stub = desc.read_text(encoding="utf-8")
    desc.write_text(stub + "Short paste.\n", encoding="utf-8")
    out, _ = env.build()  # still too short: the stub and what was pasted stay as they are
    assert out.status == "failed"
    assert desc.read_text(encoding="utf-8") == stub + "Short paste.\n"

    pasted = POSTING.replace("enterprise", "public-sector")
    desc.write_text(stub + "\n" + pasted + "\n", encoding="utf-8")
    out, runner = env.build()
    assert out.status == "built", out.message
    mine = f"# ML Engineer, Agents at Acme\n\nhttps://acme/jobs/1\n\n{pasted}\n"
    assert desc.read_text(encoding="utf-8") == mine  # yours: no fetched marker, no stub line

    env.posting = Posting(POSTING, RESUME_FORM, "describe")  # the board reads fine now
    out, _ = env.build(rebuild=True)
    assert out.status == "built", out.message
    assert desc.read_text(encoding="utf-8") == mine  # what you pasted is never replaced


def test_a_stub_is_replaced_once_the_posting_can_be_read(env):
    env.posting = Posting("", None, "")
    env.build()
    env.posting = Posting(POSTING, RESUME_FORM, "describe")
    out, _ = env.build()
    assert out.status == "built"
    assert POSTING in (env.folder() / "job_description.md").read_text(encoding="utf-8")


def test_an_existing_job_description_is_kept_and_used(env):
    desc = env.folder() / "job_description.md"
    desc.parent.mkdir(parents=True)
    mine = f"# Pasted by hand\n\n{POSTING} {BAN}\n"
    desc.write_text(mine, encoding="utf-8")
    out, _ = env.build()
    assert out.status == "built"
    assert any(BAN in f for f in out.flags)  # its text was checked, not just the board's
    assert desc.read_text(encoding="utf-8") == mine

    desc.write_text("# Edited\n\n" + POSTING, encoding="utf-8")
    out, _ = env.build(rebuild=True)
    assert out.status == "built"
    assert desc.read_text(encoding="utf-8") == "# Edited\n\n" + POSTING


def test_a_rebuild_checks_the_posting_as_it_reads_now(env):
    env.build(FakeRunner([Run(("First",))]))
    env.posting = Posting(f"{POSTING} {BAN}", RESUME_FORM, "describe")  # a rule added since
    out, _ = env.build(rebuild=True)
    assert out.status == "built" and any(BAN in f for f in out.flags)
    assert (env.folder() / "job_description.md").read_text(encoding="utf-8") == fetched(
        f"{POSTING} {BAN}"
    )


def test_an_untouched_fetched_posting_is_refreshed_unless_it_now_reads_short(env):
    env.build()
    desc = env.folder() / "job_description.md"
    newer = POSTING.replace("Python", "Go")
    env.posting = Posting(newer, RESUME_FORM, "describe")
    out, _ = env.build(rebuild=True)
    assert out.status == "built" and desc.read_text(encoding="utf-8") == fetched(newer)

    env.posting = Posting("Apply on our site.", RESUME_FORM, "describe")
    out, _ = env.build(rebuild=True)  # too short to tailor to: the last copy stays
    assert out.status == "built" and desc.read_text(encoding="utf-8") == fetched(newer)


def test_a_fetched_posting_you_edited_is_kept_but_the_fresh_one_is_still_checked(env):
    env.build()
    desc = env.folder() / "job_description.md"
    edited = desc.read_text(encoding="utf-8").replace("enterprise", "public-sector", 1)
    desc.write_text(edited, encoding="utf-8")
    env.posting = Posting(POSTING.replace("Python", "Go"), RESUME_FORM, "describe")
    out, _ = env.build(rebuild=True)
    assert out.status == "built" and desc.read_text(encoding="utf-8") == edited

    env.posting = Posting(f"{POSTING} {BAN}", RESUME_FORM, "describe")
    out, _ = env.build(rebuild=True)
    assert out.status == "built" and any(BAN in f for f in out.flags)
    assert desc.read_text(encoding="utf-8") == edited


@pytest.mark.parametrize(("codec", "bom"), [("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")])
def test_a_utf16_posting_is_checked_and_saved_back_as_utf8(env, codec, bom):
    desc = env.folder() / "job_description.md"
    desc.parent.mkdir(parents=True)
    mine = f"# Pasted by hand\n\n{POSTING} {BAN}\n"
    desc.write_bytes(bom + mine.encode(codec))  # PowerShell 5.1's > or Notepad's "Unicode"
    out, _ = env.build()
    assert out.status == "built" and any(BAN in f for f in out.flags)
    assert desc.read_text(encoding="utf-8") == mine  # the agent reads what was checked


def test_a_posting_that_still_has_nuls_fails_with_a_hint(env):
    desc = env.folder() / "job_description.md"
    desc.parent.mkdir(parents=True)
    raw = f"# Pasted\n\n{POSTING} {BAN}\n".encode("utf-16-le")  # no BOM to go by
    desc.write_bytes(raw)
    out, runner = env.build()
    assert out.status == "failed" and "save job_description.md as UTF-8" in out.message
    assert runner.prompts == [] and desc.read_bytes() == raw


AI_FORM = [*RESUME_FORM, Field("Use of AI", "choice", True, "q1", "Did you use AI to apply?")]


def test_an_ai_rule_on_the_form_is_shown_and_the_packet_still_built(env):
    env.posting = Posting(POSTING, AI_FORM, "describe")
    out, _ = env.build()
    assert out.status == "built" and env.row()["status"] == "ready"
    assert env.row()["ai_rule"] == "Use of AI: Did you use AI to apply?"
    flag = (
        'the posting has a rule on applicants using AI: "Use of AI: Did you use AI to apply?" '
        "Check it before you submit."
    )
    assert flag in out.flags
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    review = notes.split("## Review before you submit", 1)[1].split("\n## ", 1)[0]
    assert flag in review


def test_the_recorded_ai_rule_follows_the_posting_as_it_reads_now(env):
    env.posting = Posting(f"{POSTING} {BAN}", RESUME_FORM, "describe")
    out, _ = env.build()
    assert out.status == "built" and env.row()["ai_rule"] == BAN

    env.posting = Posting(POSTING, RESUME_FORM, "describe")
    (env.folder() / "job_description.md").unlink()
    out, _ = env.build(rebuild=True)  # the rule is gone from the posting: so is the record
    assert out.status == "built" and env.row()["ai_rule"] == ""


def test_a_build_still_shows_a_rule_it_cannot_record(env, monkeypatch):
    def locked(self, job_id, rule):
        raise DBError("Job database jobs.db is locked by another program")

    monkeypatch.setattr(JobDB, "set_ai_rule", locked)
    env.posting = Posting(f"{POSTING} {BAN}", RESUME_FORM, "describe")
    out, _ = env.build()
    assert out.status == "built" and any(BAN in f for f in out.flags)
    assert any("couldn't record the AI-rule check in the database" in f for f in out.flags)


def test_an_unread_form_is_flagged_as_unchecked(env):
    env.posting = Posting(POSTING, None, "page")
    out, _ = env.build()
    assert out.status == "built"
    assert "application form not read: AI rule and essay questions not checked" in out.flags
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "application form not read" in notes
    assert "The application form wasn't read" in notes.split("## Questions the application asks")[1]


def test_agent_fill_reads_form_first_for_unreadable_board(env, monkeypatch):
    from job_pipeline import agent_fill

    read_calls = []

    def fake_read_form(url, spec, log_dir, **kw):
        read_calls.append((url, spec))
        return (
            [
                Field("First Name", "short", True, "first_name"),
                Field("Why Acme?", "long", True, "q_essay", description="Share your motivations"),
            ],
            "Please tell us about your experience.",
            None,
        )

    monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
    env.posting = Posting(POSTING, None, "page")
    out, _ = env.build(agent_fill=True, essays=True)
    assert out.status == "built"
    assert len(read_calls) == 1
    assert "application form not read" not in "\n".join(out.flags)
    assert (env.folder() / apply.ANSWERS).is_file()


def test_a_build_flags_a_form_read_whose_agent_failed(env, monkeypatch):
    from job_pipeline import agent, agent_fill

    res = agent.RunResult(returncode=1, timed_out=False, out="Invalid API key", err="")
    monkeypatch.setattr(agent, "run_headless", lambda *a, **kw: res)
    monkeypatch.setattr(agent_fill, "agent_fill_argv", lambda *a, **kw: ["claude"])
    env.posting = Posting(POSTING, None, "page")
    out, _ = env.build(agent_fill=True, essays=True)
    assert out.status == "built"
    said = "application form read failed: the browser agent exited with code 1: Invalid API key"
    assert said in out.flags
    assert "application form not read: AI rule and essay questions not checked" in out.flags
    assert said in (env.folder() / "notes.md").read_text(encoding="utf-8")


def test_a_builds_form_read_keeps_its_cost_where_the_runner_keeps_its_own(env, monkeypatch):
    from job_pipeline import agent_fill

    given = []
    monkeypatch.setattr(
        agent_fill, "read_form", lambda *a, **kw: given.append(kw["spend"]) or ([], "", None)
    )
    env.posting = Posting(POSTING, None, "page")
    runner = FakeRunner()
    runner.spend = object()
    env.build(runner, agent_fill=True)
    assert given == [runner.spend]


FORM_URL = "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=1"  # job #1's


def saved_read(env, *fields, **kw):
    """Keep a browser read of job #1's form, as the review does; the folder it is in."""
    from job_pipeline import agent_fill

    folder = env.tmp / "runs" / "forms"
    agent_fill.save_form(folder / "1.json", list(fields), **{"url": FORM_URL, **kw})
    return folder


def test_agent_fill_uses_the_reviews_browser_read_and_says_so(env, monkeypatch):
    from job_pipeline import agent_fill

    monkeypatch.setattr(agent_fill, "read_form", lambda *a, **kw: pytest.fail("read again"))
    folder = saved_read(env, Field("Why Acme?", "long", True, "q_essay", "Share your motivations"))
    env.posting = Posting("", None, "page")  # the page the board gives has no text
    kept = agent_fill.load_form(folder / "1.json")
    agent_fill.save_form(folder / "1.json", kept, url=FORM_URL, text=POSTING)
    out, _ = env.build(agent_fill=True, essays=True, browser_forms=folder)
    assert out.status == "built", out.message
    assert "application form not read" not in "\n".join(out.flags)
    assert "## 1. Why Acme?" in (env.folder() / apply.ANSWERS).read_text(encoding="utf-8")
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    asks = notes.split("## Questions the application asks")[1]
    assert "The form as the browser read it on 20" in asks and "used again for this build" in asks


def test_a_rule_on_using_ai_the_saved_read_found_is_shown(env, monkeypatch):
    folder = saved_read(env, Field("Resume", "file", True, "resume"), rule=BAN)
    env.posting = Posting(POSTING, None, "page")
    out, _ = env.build(agent_fill=True, browser_forms=folder)
    assert out.status == "built" and any(BAN in f for f in out.flags)


def test_agent_fill_reads_the_form_when_the_saved_read_is_another_pages(env, monkeypatch):
    from job_pipeline import agent_fill

    reads = []

    def fake_read_form(url, spec, log_dir, **kw):
        reads.append(url)
        return [Field("First Name", "short", True, "first_name")], "Apply here.", None

    monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
    folder = saved_read(env, Field("Resume", "file", True, "resume"), url="https://beta/jobs/1")
    env.posting = Posting(POSTING, None, "page")
    out, _ = env.build(agent_fill=True, browser_forms=folder)
    assert out.status == "built" and reads == [FORM_URL]
    assert "used again" not in (env.folder() / "notes.md").read_text(encoding="utf-8")


def test_agent_fill_reads_the_form_on_the_fill_steps_browser_profile(env, monkeypatch):
    from job_pipeline import agent_fill

    reads = []

    def fake_read_form(url, spec, log_dir, **kw):
        reads.append(kw)
        return [Field("First Name", "short", True, "first_name")], "Apply here.", None

    monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
    env.posting = Posting(POSTING, None, "page")
    profile = env.tmp / "profiles" / "pat" / "browser-profile"
    out, _ = env.build(agent_fill=True, browser_channel="msedge", browser_profile=profile)
    assert out.status == "built"
    [kw] = reads
    assert (kw["browser_channel"], kw["user_data_dir"]) == ("msedge", profile)


def test_agent_fill_leaves_a_form_read_stopped_by_a_blocker_unread_for_the_fill(env, monkeypatch):
    """The build doesn't hand a blocker over: the form stays unread, so notes.md says so and
    the fill step after the build (cli._agent_fill) reads it again, handing it over there."""
    from job_pipeline import agent_fill

    reads = []

    def stopped(url, spec, log_dir, **kw):
        reads.append(kw)
        return [], "", "a sign-in or account step"

    monkeypatch.setattr(agent_fill, "read_form", stopped)
    env.posting = Posting(POSTING, None, "page")
    profile = env.tmp / "browser-profile"
    out, _ = env.build(agent_fill=True, essays=True, browser_profile=profile)
    assert out.status == "built" and len(reads) == 1
    assert reads[0]["user_data_dir"] == profile
    assert "application form read stopped: a sign-in or account step" in out.flags
    assert "application form not read: AI rule and essay questions not checked" in out.flags
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "The application form wasn't read" in notes  # what the fill step reads it again for
    assert not (env.folder() / apply.ANSWERS).exists()


def test_agent_fill_builds_and_shows_an_ai_rule_its_form_read_finds(env, monkeypatch):
    from job_pipeline import agent_fill

    def fake_read_form(url, spec, log_dir, **kw):
        return (
            [
                Field(
                    "AI Policy",
                    "choice",
                    True,
                    "ai_rule",
                    description=(
                        "Applicants must not use generative AI to complete this application."
                    ),
                ),
            ],
            "Our AI policy strictly prohibits AI use.",
            None,
        )

    monkeypatch.setattr(agent_fill, "read_form", fake_read_form)
    env.posting = Posting(POSTING, None, "page")
    out, _ = env.build(agent_fill=True)
    assert out.status == "built"
    assert any('a rule on applicants using AI: "AI Policy' in f for f in out.flags)


def test_a_clean_build_has_nothing_flagged(env):
    out, _ = env.build()
    assert out.flags == []
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    check = f"- {apply.CHECK_CLAIMS}"
    assert f"## Review before you submit\n\n{check}\n\nNothing else flagged.\n" in notes


ESSAY = Field("Why do you want to work at Acme?", "long", True, "q2", "In 200 words or fewer.")


def test_review_flags_come_from_the_documents_the_reply_and_the_form(env):
    env.posting = Posting(POSTING, [*LETTER_FORM, ESSAY], "describe")
    resume_reply = (
        'Tailored it.\n```json\n{"output": "1_Acme_MLEngineer_Resume.docx", '
        '"questions": ["Lead with the Kaggle win?"], "uncovered": ["Go experience"], '
        '"placeholders": [], "summary": "Led with agents."}\n```'
    )
    letter_reply = (
        '```json\n{"output": "x", "questions": [], "uncovered": [], '
        '"placeholders": ["[start date]", "[footer note]"], "summary": "Wrote it."}\n```'
    )
    runner = FakeRunner(
        [
            Run(reply=resume_reply),
            Run(("Dear [Hiring Manager],", "I can start [start date]."), reply=letter_reply),
        ]
    )
    out, _ = env.build(runner)
    assert out.status == "built"
    letter = "1_Acme_MLEngineer_Cover_Letter.docx"
    assert out.flags == [
        f"{letter} has blanks to fill: [Hiring Manager], [start date]",
        "the agent reports blanks in the cover letter: [footer note]",
        "would have asked: Lead with the Kaggle win?",
        "not covered by the resume: Go experience",
        "the form has 1 required essay question to write yourself (see below)",
    ]
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    review = notes.split("## Review before you submit\n\n", 1)[1].split("\n## ", 1)[0]
    assert review.strip().splitlines() == [f"- {f}" for f in (apply.CHECK_CLAIMS, *out.flags)]
    assert ui.review_checks(env.folder()) == [apply.CHECK_CLAIMS, *out.flags]  # the page's list
    questions = notes.split("## Questions the application asks\n\n", 1)[1].split("\n## ", 1)[0]
    assert "- Why do you want to work at Acme?: In 200 words or fewer." in questions
    said = notes.split("## What the agent said\n\n", 1)[1]
    assert "### Resume\n\nTailored it." in said and "### Cover letter\n\n```json" in said


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (Path.unlink, f"{RESUME} was deleted by a later run"),
        (
            lambda p: p.write_text("not a docx", encoding="utf-8"),
            f"{RESUME} isn't a readable Word file: a later run changed it",
        ),
    ],
)
def test_a_resume_the_letter_run_deletes_or_breaks_fails_the_build(env, damage, message):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    resume = env.folder() / RESUME
    out, runner = env.build(FakeRunner([Run(), Run(during=lambda: damage(resume))]))
    assert (out.status, out.message) == ("failed", message)
    assert len(runner.prompts) == 2  # the resume passed its own check first
    assert env.row()["status"] == "new" and not (env.folder() / "notes.md").exists()


def test_review_flags_read_the_documents_as_they_are_once_every_run_is_done(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    rewrite = lambda: write_docx(env.folder() / RESUME, ["Led a team of [N] engineers."])  # noqa: E731
    out, _ = env.build(FakeRunner([Run(), Run(during=rewrite)]))
    assert out.status == "built"
    assert out.flags == [f"{RESUME} has blanks to fill: [N]"]


def test_a_blank_in_a_footnote_is_flagged_and_a_footnotes_number_is_not(env):
    def rewrite():
        path = env.folder() / RESUME
        write_docx(path, ["Grew sales.</w:t><w:footnoteReference w:id='1'/><w:t>"])
        with zipfile.ZipFile(path, "a") as z:
            note = "<w:p><w:r><w:footnoteRef/><w:t>By [percent].</w:t></w:r></w:p>"
            note = f'<w:footnote w:id="1">{note}</w:footnote>'
            z.writestr("word/footnotes.xml", f"<w:footnotes {W}>{note}</w:footnotes>")

    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, _ = env.build(FakeRunner([Run(), Run(during=rewrite)]))
    assert out.flags == [f"{RESUME} has blanks to fill: [percent]"]


def test_a_resume_with_a_blank_is_flagged_too(env):
    out, _ = env.build(FakeRunner([Run(("Jane Doe", "Led a team of [N] engineers."))]))
    assert out.flags == ["1_Acme_MLEngineer_Resume.docx has blanks to fill: [N]"]


def test_a_rebuild_moves_the_last_packet_aside_and_keeps_its_folder(env):
    out, _ = env.build(FakeRunner([Run(("First",))]))
    assert out.status == "built"
    with JobDB(env.db_path) as db:  # renamed since: the stored packet folder is still used
        db.conn.execute("UPDATE jobs SET title = 'Staff Engineer' WHERE id = 1")
        db.conn.commit()
    out, _ = env.build(FakeRunner([Run(("Second",))]), rebuild=True)
    folder = env.folder()
    assert (out.status, out.packet, out.flags) == ("built", "1_Acme_MLEngineer", [])
    assert apply.docx_text(folder / "1_Acme_MLEngineer_Resume.docx") == "Second"
    assert apply.docx_text(folder / "old-1" / "1_Acme_MLEngineer_Resume.docx") == "First"
    assert (folder / "old-1" / "notes.md").is_file()
    assert (env.row()["status"], env.row()["packet"]) == ("ready", "1_Acme_MLEngineer")
    assert not (env.apps / "1_Acme_StaffEngineer").exists()


def test_a_failed_rebuild_puts_the_last_packet_back(env):
    env.build(FakeRunner([Run(("First",))]))
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    out, _ = env.build(FakeRunner([Run(broken=True)]), rebuild=True)
    folder = env.folder()
    assert out.status == "failed"
    assert apply.docx_text(folder / "1_Acme_MLEngineer_Resume.docx") == "First"
    assert (folder / "notes.md").read_text(encoding="utf-8") == notes
    assert not (folder / "old-1").exists()
    bad = folder / ".work" / "1_Acme_MLEngineer_Resume.docx"  # the failed one, for inspection
    assert bad.read_text(encoding="utf-8") == "not a docx"
    assert (env.row()["status"], env.row()["packet"]) == ("ready", "1_Acme_MLEngineer")


def set_back_to_new(env):
    with JobDB(env.db_path) as db:
        db.update(1, status="new")


def test_a_failed_build_of_a_job_set_back_to_new_puts_its_packet_back(env):
    built(env)
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    set_back_to_new(env)
    folder = env.folder()
    before = tree(folder)
    out, _ = env.build(FakeRunner([Run(broken=True)]))
    assert (out.status, out.message) == ("failed", f"{RESUME} isn't a readable Word file")
    assert (env.row()["status"], env.row()["packet"]) == ("new", folder.name)
    assert not (folder / "old-1").exists()
    after = {n: b for n, b in tree(folder).items() if Path(n).parts[0] not in (".work", "resume")}
    assert after == before
    assert undo(env, "resume").status == "undone"  # its last change can still be undone


def test_a_stale_file_beside_another_folders_packet_stays_aside(env):
    built(env)
    set_back_to_new(env)
    with JobDB(env.db_path) as db:  # renamed since, so it builds in a folder of its own
        db.update(1, title="Staff Engineer")
    folder = env.apps / apply.packet_for(env.row())
    assert folder != env.folder()
    write_docx(folder / f"{folder.name}_Resume.docx", ["Old attempt"])
    out, _ = env.build(FakeRunner([Run(save=False)]))
    assert out.status == "failed" and out.packet == folder.name
    assert not (folder / f"{folder.name}_Resume.docx").exists()
    old = folder / "old-1" / f"{folder.name}_Resume.docx"
    assert apply.docx_text(old) == "Old attempt"


def test_a_failed_rebuild_puts_back_what_it_can_when_word_holds_a_file(env, monkeypatch):
    env.build(FakeRunner([Run(("First",))]))
    folder = env.folder()
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    real = os.replace

    def replace(src, dst):
        if Path(src).name == RESUME and Path(dst).parent.name == ".work":
            raise PermissionError("in use")  # Word has this run's new resume open
        return real(src, dst)

    monkeypatch.setattr(apply.os, "replace", replace)
    out, _ = env.build(FakeRunner([Run(broken=True)]), rebuild=True)
    assert (out.status, out.message) == (
        "failed",
        f"{RESUME} isn't a readable Word file; the last packet is still in old-1/: couldn't "
        f"restore {RESUME} (is it open in Word?)",
    )
    assert (folder / "notes.md").read_text(encoding="utf-8") == notes  # restored regardless
    assert apply.docx_text(folder / "old-1" / RESUME) == "First"
    assert (folder / RESUME).read_text(encoding="utf-8") == "not a docx"
    assert not (folder / ".lock").exists()


def test_a_stale_snapshot_of_a_job_built_since_is_skipped(env):
    stale = env.row()  # "new" when the command read it, before building earlier jobs
    env.build(FakeRunner([Run(("First",))]))  # another run built it meanwhile
    before = tree(env.folder())
    out, runner = env.build(row=stale)
    assert (out.status, out.message) == ("skipped", "its status is now ready")
    assert runner.prompts == [] and len(env.reads) == 1
    assert tree(env.folder()) == before


def test_a_ready_snapshot_of_a_job_applied_since_is_not_rebuilt(env):
    env.build(FakeRunner([Run(("First",))]))
    stale = env.row()
    with JobDB(env.db_path) as db:
        db.update(1, status="applied", submitted="2026-11-20")
    before = tree(env.folder())
    out, runner = env.build(row=stale, rebuild=True)
    assert (out.status, out.message) == ("skipped", "its status is now applied")
    assert runner.prompts == [] and tree(env.folder()) == before
    assert env.row()["status"] == "applied"


def test_a_job_deleted_since_it_was_read_fails(env):
    stale = env.row()
    with JobDB(env.db_path) as db:
        db.conn.execute("DELETE FROM jobs WHERE id = 1")
        db.conn.commit()
    out, runner = env.build(row=stale)
    assert (out.status, out.message) == ("failed", "the job is no longer in the database")
    assert runner.prompts == [] and not (env.folder() / ".lock").exists()


def test_a_missing_prompt_fails_the_job_and_puts_a_rebuild_back(env):
    env.build(FakeRunner([Run(("First",))]))
    empty = env.tmp / "prompts"
    empty.mkdir()
    out, runner = env.build(prompts_dir=empty, prefs=Prefs(resume_prompt="missing"), rebuild=True)
    assert out.status == "failed" and out.message.startswith("No prompt named 'missing'")
    folder = env.folder()
    assert apply.docx_text(folder / RESUME) == "First" and not (folder / "old-1").exists()
    assert runner.prompts == [] and not (folder / ".lock").exists()
    assert env.row()["status"] == "ready"


def test_an_agent_cli_that_is_not_installed_fails_just_that_job(env, monkeypatch):
    monkeypatch.setattr(agent.shutil, "which", lambda name: None)
    out, _ = env.build(apply.Runner())
    assert (out.status, out.message) == ("failed", "'claude' CLI not found on PATH")
    assert not (env.folder() / ".lock").exists() and env.row()["status"] == "new"


def test_a_build_already_running_on_the_packet_is_left_alone(env):
    lock = env.folder() / ".lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("", encoding="utf-8")
    out, runner = env.build()
    assert out.status == "failed"
    assert out.message == f"another job-pipeline run is building it (delete {lock} if not)"
    assert lock.exists() and runner.prompts == [] and env.reads == []
    assert sorted(p.name for p in lock.parent.iterdir()) == [".lock"]


def test_the_lock_is_held_during_the_run_and_removed_even_on_failure(env):
    lock = env.folder() / ".lock"
    held = []
    out, _ = env.build(FakeRunner([Run(save=False, during=lambda: held.append(lock.exists()))]))
    assert out.status == "failed" and held == [True] and not lock.exists()


def test_the_lock_is_removed_when_the_run_is_interrupted(env):
    def interrupt():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        env.build(FakeRunner([Run(during=interrupt)]))
    assert not (env.folder() / ".lock").exists()
    assert env.row()["status"] == "new"


def test_an_interactive_build_opens_a_session_on_the_prompt_file(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, runner = env.build(FakeRunner([Run(returncode=1), Run()]), interactive=True)
    assert out.status == "built", out.message  # a session's exit code doesn't decide it
    assert [c[0] for c in runner.calls] == ["interactive", "interactive"]
    line = "Read .work/prompt.md in this folder and follow it."
    assert runner.lines == [line, line]
    resume_note = apply.run_note("resume", output="1_Acme_MLEngineer_Resume.docx", interactive=True)
    assert runner.prompts[0].endswith("\n\n" + resume_note)  # what .work/prompt.md held
    assert "The resume being sent is `1_Acme_MLEngineer_Resume.docx`" in runner.prompts[1]
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "with claude (interactive)" in notes and "(interactive session)" in notes
    assert not (env.folder() / ".work").exists()


def test_an_interactive_session_that_saves_nothing_fails(env):
    out, runner = env.build(FakeRunner([Run(save=False)]), interactive=True)
    assert runner.calls[0][0] == "interactive"
    assert (out.status, out.message) == (
        "failed",
        "the agent didn't save 1_Acme_MLEngineer_Resume.docx",
    )
    assert env.row()["status"] == "new"


def test_a_status_changed_while_building_is_left_as_it_is(env):
    def applied_meanwhile():
        with JobDB(env.db_path) as other:  # you, in another terminal
            other.update(1, status="applied", submitted="2026-11-20")

    out, _ = env.build(FakeRunner([Run(during=applied_meanwhile)]))
    flag = "its status changed while building, so the database was left as it was"
    assert out.status == "built" and out.flags == [flag]
    assert (env.row()["status"], env.row()["packet"]) == ("applied", "")
    assert f"- {flag}" in (env.folder() / "notes.md").read_text(encoding="utf-8")


def test_a_row_deleted_while_building_is_flagged(env):
    def deleted_meanwhile():
        with JobDB(env.db_path) as other:
            other.conn.execute("DELETE FROM jobs WHERE id = 1")
            other.conn.commit()

    out, _ = env.build(FakeRunner([Run(during=deleted_meanwhile)]))
    assert out.status == "built"
    assert out.flags == ["couldn't mark it ready in the database: No job with id 1"]


def test_a_work_file_still_in_use_is_flagged_not_fatal(env, monkeypatch):
    import shutil

    real = shutil.rmtree

    def rmtree(path, *args, onexc=None, **kw):
        if Path(path).name == ".work" and onexc:  # Word still has a file in it open
            return onexc(os.unlink, str(Path(path) / "draft.docx"), PermissionError())
        return real(path, *args, onexc=onexc, **kw)

    monkeypatch.setattr(apply.shutil, "rmtree", rmtree)
    out, _ = env.build()
    flag = "couldn't remove .work (a file is in use or read-only)"
    assert out.status == "built" and out.flags == [flag]
    assert env.row()["status"] == "ready" and not (env.folder() / "resume").exists()
    assert f"- {flag}" in (env.folder() / "notes.md").read_text(encoding="utf-8")


@pytest.fixture
def read_only(request):
    """Make paths read-only (files, and folders on POSIX); writable again after the test."""
    made: list[Path] = []

    def make(path: Path) -> Path:
        mode = stat.S_IREAD | (stat.S_IEXEC if path.is_dir() else 0)
        os.chmod(path, mode)
        made.append(path)
        return path

    yield make
    for path in reversed(made):
        if path.exists():
            os.chmod(path, stat.S_IRWXU)


def test_read_only_resume_sources_are_copied_and_cleaned_up_every_time(env, read_only):
    read_only(env.resume / "profile.md")
    (env.resume / "assets").mkdir()
    read_only(write_docx(env.resume / "assets" / "logo.docx", ["Logo"]))
    read_only(env.resume / "assets")  # copytree copies a folder's mode as well
    for rebuild in (False, True):
        out, _ = env.build(rebuild=rebuild)
        assert (out.status, out.flags) == ("built", []), out.message
        assert not (env.folder() / "resume").exists()


def test_remove_clears_read_only_bits_and_retries(tmp_path, read_only):
    top = tmp_path / "copy"
    (top / "sub").mkdir(parents=True)
    (top / "a.md").write_text("a", encoding="utf-8")
    (top / "sub" / "b.md").write_text("b", encoding="utf-8")
    read_only(top / "a.md")
    read_only(top / "sub" / "b.md")
    read_only(top / "sub")
    assert apply.remove_tree(top) and not top.exists()


@pytest.mark.parametrize(
    ("func", "var", "default"),
    [
        (apply.applications_root, "JOB_PIPELINE_APPLICATIONS", "applications"),
        (apply.resume_root, "JOB_PIPELINE_RESUME_DIR", "resume"),
    ],
)
def test_roots_come_from_the_environment_relative_to_the_project(tmp_path, func, var, default):
    root = tmp_path / "project"
    assert func(root, {}) == root / default
    assert func(root, {var: "  "}) == root / default
    assert func(root, {var: "data/x"}) == root / "data" / "x"
    elsewhere = tmp_path / "elsewhere"
    assert func(root, {var: str(elsewhere)}) == elsewhere
    assert func(root, {var: "~/x"}) == Path("~/x").expanduser()


def test_roots_read_os_environ_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_PIPELINE_APPLICATIONS", "packets")
    assert apply.applications_root(tmp_path) == tmp_path / "packets"


def test_ensure_root_keeps_packets_out_of_git(tmp_path):
    root = tmp_path / "a" / "applications"
    apply.ensure_root(root)
    assert (root / ".gitignore").read_text(encoding="utf-8") == "*\n"
    (root / ".gitignore").write_text("*\n!keep.md\n", encoding="utf-8")
    apply.ensure_root(root)  # an existing one is the user's
    assert (root / ".gitignore").read_text(encoding="utf-8") == "*\n!keep.md\n"


def test_open_packet_opens_the_link_and_reveals_the_folder(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(apply.webbrowser, "open", lambda url: calls.append(("browser", url)))
    monkeypatch.setattr(apply, "_reveal", lambda path: calls.append(("folder", path)))
    assert apply.open_packet("https://acme/jobs/1", tmp_path) == ""
    assert apply.open_packet("", tmp_path) == ""  # no link stored: just the folder
    assert calls == [("browser", "https://acme/jobs/1"), ("folder", tmp_path), ("folder", tmp_path)]


@pytest.mark.parametrize(
    "link",
    [
        "C:\\Windows\\System32\\calc.exe",
        "file:///C:/Windows/System32/calc.exe",
        "javascript:alert(1)",
        "\\\\server\\share\\run.bat",
        "https://",
    ],
)
def test_open_packet_never_hands_the_browser_a_link_that_is_not_a_web_page(
    tmp_path, monkeypatch, link
):
    # On Windows the browser module opens a link with os.startfile, which runs a local program.
    calls = []
    monkeypatch.setattr(apply.webbrowser, "open", lambda url: calls.append(("browser", url)))
    monkeypatch.setattr(apply, "_reveal", lambda path: calls.append(("folder", path)))
    assert apply.open_packet(f" {link} ", tmp_path) == link  # the skipped link, to report
    assert calls == [("folder", tmp_path)]


def test_open_packet_opens_a_web_link_stored_with_surrounding_space(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(apply.webbrowser, "open", calls.append)
    monkeypatch.setattr(apply, "_reveal", lambda path: None)
    assert apply.open_packet(" HTTPS://acme/jobs/1\n", tmp_path) == ""
    assert calls == ["HTTPS://acme/jobs/1"]


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("darwin", ["open"]), ("linux", ["xdg-open"]), ("win32", "startfile")],
)
def test_reveal_uses_the_platforms_file_manager(tmp_path, monkeypatch, platform, expected):
    calls = []
    monkeypatch.setattr(apply.sys, "platform", platform)
    monkeypatch.setattr(apply.subprocess, "Popen", lambda argv: calls.append(argv))
    monkeypatch.setattr(apply.os, "startfile", lambda p: calls.append("startfile"), raising=False)
    apply._reveal(tmp_path)
    assert calls == [[*expected, str(tmp_path)] if isinstance(expected, list) else expected]


def test_notes_name_other_documents_the_application_asks_for(env):
    form = [*RESUME_FORM, Field("Unofficial transcript", "file", True, "transcript")]
    env.posting = Posting(POSTING, form, "describe")
    env.build()
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "- The application also asks for: Transcript\n" in notes
    assert "- Job #1, built 2026-11-20 with claude (headless)\n" in notes


def test_a_packet_folder_that_cannot_be_made_fails_just_that_job(env):
    env.apps.mkdir()
    env.folder().write_text("a file in the way", encoding="utf-8")
    out, runner = env.build()
    assert out.status == "failed" and out.message.startswith("couldn't create the packet folder")
    assert runner.prompts == [] and env.folder().read_text(encoding="utf-8") == "a file in the way"


# --- postings saved by `job-pipeline add` ---

PASTED = " ".join(["Pasted posting: build agents for customers in Python."] * 8)
PAGE = " ".join(["Text the page shows when it is read again by apply."] * 8)


def test_a_pasted_posting_is_kept_over_what_the_page_says(env):
    path = apply.save_posting(env.row(), PASTED, env.apps)
    assert path == env.folder() / "job_description.md"
    assert (env.apps / ".gitignore").is_file()  # packets are never committed
    env.posting = Posting(PAGE, None, "page")
    out, _ = env.build()
    assert out.status == "built"
    text = path.read_text(encoding="utf-8")
    assert PASTED in text and PAGE not in text


def test_a_pasted_posting_still_gets_the_ai_rule_check(env):
    apply.save_posting(env.row(), f"{PASTED} {BAN}", env.apps)
    env.posting = Posting("", None, "")
    out, _ = env.build()
    assert out.status == "built" and any(BAN in f for f in out.flags)


def test_a_posting_read_from_the_link_is_refreshed_but_survives_a_dead_page(env):
    path = apply.save_posting(env.row(), PASTED, env.apps, fetched=True, today=date(2026, 11, 20))
    assert "job-pipeline: fetched 2026-11-20" in path.read_text(encoding="utf-8")
    env.posting = Posting("", None, "")  # the page no longer reads
    assert env.build()[0].status == "built"
    assert PASTED in path.read_text(encoding="utf-8")
    env.posting = Posting(PAGE, None, "page")
    assert env.build(rebuild=True)[0].status == "built"
    assert PAGE in path.read_text(encoding="utf-8")


def add_pasted(env, monkeypatch, text=PASTED, title="ML Enginer"):
    """Enter a job with `job-pipeline add` and a pasted posting; its row."""
    monkeypatch.setenv("JOB_PIPELINE_RESUME_DIR", str(env.resume))
    monkeypatch.setenv("JOB_PIPELINE_APPLICATIONS", str(env.apps))
    monkeypatch.setattr(agent.shutil, "which", lambda name: str(env.tmp / "bin" / name))
    (env.tmp / "sources.yaml").write_text("{}\n", encoding="utf-8")
    (env.tmp / "pasted.txt").write_text(text, encoding="utf-8")
    args = ["add", "https://beta.example/jobs/2", "--company", "Beta", "--title", title,
            "--posting-file", str(env.tmp / "pasted.txt"), "--llm", "none", "--no-apply",
            "--db", str(env.db_path), "--sources", str(env.tmp / "sources.yaml")]  # fmt: skip
    assert cli.main(args) == 0
    with JobDB(env.db_path, create=False) as db:
        return max(db.list(), key=lambda r: r["id"])


@pytest.mark.parametrize("fix", [{"title": "ML Engineer"}, {"company": "Gamma"}])
def test_a_pasted_posting_is_built_from_after_a_correction(env, monkeypatch, fix):
    row = add_pasted(env, monkeypatch)
    assert not started(row)  # a scan may still update it
    with JobDB(env.db_path, create=False) as db:
        db.update(row["id"], **fix)
    env.posting = Posting("", None, "")  # the page can't be read
    out, _ = env.build(job_id=row["id"])
    assert out.status == "built", out.message
    text = (env.apps / env.row(row["id"])["packet"] / "job_description.md").read_text("utf-8")
    assert PASTED in text


def test_a_posting_pasted_into_a_builds_stub_is_kept_after_a_correction(env):
    env.posting = Posting("", None, "")
    assert env.build()[0].status == "failed"
    stub = env.folder() / "job_description.md"
    stub.write_text(stub.read_text(encoding="utf-8") + PASTED, encoding="utf-8")
    with JobDB(env.db_path, create=False) as db:
        db.update(1, title="Platform Engineer")
    assert not started(env.row())
    out, _ = env.build()
    assert out.status == "built", out.message
    assert PASTED in stub.read_text(encoding="utf-8")


def test_a_reused_id_never_picks_up_the_deleted_jobs_posting(env, monkeypatch):
    old = add_pasted(env, monkeypatch)
    with JobDB(env.db_path, create=False) as db:
        db.remove_company("Beta")
        db.add([Job("Delta", "Data Engineer", "https://delta/1")], "2026-11-20")
        new = max(db.list(), key=lambda r: r["id"])
        assert new["id"] == old["id"]
        db.update(new["id"], title="Data Analyst")
    env.posting = Posting("", None, "")
    out, _ = env.build(job_id=new["id"])
    assert out.status == "failed" and "paste it into" in out.message


def test_a_saved_posting_folder_that_isnt_a_plain_name_is_ignored(env):
    for name in ("..", "../other", "a/b"):
        assert apply.packet_for({**env.row(), "posting_folder": name}) == "1_Acme_MLEngineer"


# --- essay answers (--essays) ---

CHANGED = Field("Tell us about a time you changed your mind.", "long", True, "q3", "Max 60 chars.")
ESSAY_FORM = [*RESUME_FORM, ESSAY, CHANGED]
WHY = "I want to build [product] agents at Acme."  # 8 words
STORY = "I swapped our ranker for a smaller model after an A/B test."  # 59 characters


def answers(*drafts):
    return {"answers": [{"number": i, "answer": d} for i, d in enumerate(drafts, 1)]}


def questions_section(notes: str) -> str:
    return notes.split("## Questions the application asks\n\n", 1)[1].split("\n## ", 1)[0]


def test_essays_are_drafted_with_the_letter_prompt_in_questions_mode(env):
    from job_pipeline import prompts

    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    reply = '```json\n{"placeholders": ["[product]"], "summary": "Two drafts."}\n```'
    runner = FakeRunner([Run(), Run(answers=answers(WHY, STORY), reply=reply)])
    out, _ = env.build(runner, essays=True)
    assert out.status == "built", out.message
    assert (out.files, out.drafted) == ([RESUME], 2)  # answers are pasted in, not uploaded
    letter = prompts.render(prompts.find("cover-letter", None), {"name": "1_Acme_MLEngineer"})
    letter = letter.replace("\r\n", "\n")  # as the agent gets it, from a CRLF checkout too
    note = apply.run_note(
        "questions",
        output=".work/answers.json",
        resume=RESUME,
        questions=[ESSAY, CHANGED],
    )
    assert runner.prompts[1] == f"{letter}\n\n{note}"
    assert runner.logs[1] == env.folder() / ".work" / "questions"
    assert (env.folder() / "answers.md").read_text(encoding="utf-8") == (
        "# Essay answers: ML Engineer, Agents at Acme\n\n"
        "Drafts for the application form's required essay questions. Check every claim, fill "
        "each [placeholder] and keep to the limit, then paste each answer into the form.\n\n"
        "## 1. Why do you want to work at Acme?\n\n"
        "Help text: In 200 words or fewer.\n\n"
        f"```text\n{WHY}\n```\n\n"
        "Length: 8 of 200 words\n\n"
        "## 2. Tell us about a time you changed your mind.\n\n"
        "Help text: Max 60 chars.\n\n"
        f"```text\n{STORY}\n```\n\n"
        "Length: 59 of 60 characters\n"
    )
    assert out.flags == [
        "answers.md has blanks to fill: [product]",
        "the form has 2 required essay questions: drafts in answers.md to review before you "
        "paste them in (see below)",
    ]
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    questions = questions_section(notes)
    assert questions.startswith("Drafts are in answers.md: check each, fill its blanks")
    assert "- Why do you want to work at Acme?: In 200 words or fewer." in questions
    assert "### Essay answers\n\n```json" in notes
    assert notes.count("cover-letter (bundled") == 1  # one prompt file, listed once
    assert not (env.folder() / ".work").exists()


def test_a_draft_over_its_limit_or_missing_is_flagged(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    longer = STORY + " It cut latency in half."  # 83 characters
    runner = FakeRunner([Run(), Run(answers=[{"number": 2, "answer": longer}])])
    out, _ = env.build(runner, essays=True)
    assert out.status == "built" and out.drafted == 1
    assert out.flags[-2:] == [
        "answers.md has no draft for question 1: write it yourself",
        "answers.md question 2 runs over its limit: 83 of 60 characters: 23 over",
    ]
    text = (env.folder() / "answers.md").read_text(encoding="utf-8")
    assert (
        "## 1. Why do you want to work at Acme?\n\nHelp text: In 200 words or fewer.\n\n"
        "(no draft: write this one yourself)\n\n## 2." in text
    )


def test_a_draft_holding_a_code_fence_gets_a_longer_fence(env):
    env.posting = Posting(POSTING, [*RESUME_FORM, ESSAY], "describe")
    draft = "I wrote ```pip install``` docs."
    env.build(FakeRunner([Run(), Run(answers=answers(draft))]), essays=True)
    text = (env.folder() / "answers.md").read_text(encoding="utf-8")
    assert f"````text\n{draft}\n````\n" in text


def test_essays_come_after_the_cover_letter_and_use_the_resume_being_sent(env):
    env.posting = Posting(POSTING, [*LETTER_FORM, ESSAY], "describe")
    out, runner = env.build(essays=True)
    assert out.status == "built" and len(runner.prompts) == 3
    assert "Write in letter mode" in runner.prompts[1]
    assert "Write in questions mode" in runner.prompts[2]
    assert f"The resume being sent is `{RESUME}`" in runner.prompts[2]
    assert out.files == [RESUME, "1_Acme_MLEngineer_Cover_Letter.docx"]


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (Run(save=False), "the agent didn't save .work/answers.json"),
        (Run(answers="not json"), "the agent's answers in .work/answers.json aren't readable: "),
        (Run(answers={"drafts": []}), "the agent's answers in .work/answers.json aren't readable"),
    ],
)
def test_essays_the_agent_does_not_save_fail_the_build(env, run, message):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    out, _ = env.build(FakeRunner([Run(), run]), essays=True)
    assert out.status == "failed" and out.message.startswith(message)
    assert env.row()["status"] == "new" and not (env.folder() / "notes.md").exists()
    assert not (env.folder() / "answers.md").exists()


def test_answers_left_by_a_failed_run_are_not_taken_for_this_runs(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    out, _ = env.build(FakeRunner([Run(), Run(returncode=1)]), essays=True)
    assert out.status == "failed" and (env.folder() / ".work" / "answers.json").is_file()
    out, _ = env.build(FakeRunner([Run(), Run(save=False)]), essays=True)
    assert out.status == "failed"
    assert out.message.startswith("the agent didn't save .work/answers.json; ")


def test_a_posting_with_an_ai_rule_still_gets_drafted_answers(env):
    env.posting = Posting(POSTING, [*AI_FORM, ESSAY], "describe")
    out, _ = env.build(essays=True)
    assert out.status == "built" and out.drafted == 1
    assert (env.folder() / "answers.md").is_file()
    assert any("rule on applicants using AI" in f for f in out.flags)


@pytest.mark.parametrize("form", [RESUME_FORM, None])
def test_essays_without_essay_questions_on_the_form_run_nothing_more(env, form):
    env.posting = Posting(POSTING, form, "describe" if form else "page")
    out, runner = env.build(essays=True)
    assert out.status == "built" and len(runner.prompts) == 1
    assert not (env.folder() / "answers.md").exists()


def test_without_essays_the_notes_say_how_to_have_them_drafted(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    out, runner = env.build()
    assert len(runner.prompts) == 1 and out.drafted == 0
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert questions_section(notes).startswith(
        "Write these yourself, or have them drafted with `job-pipeline apply 1 --essays-only`."
    )


def test_an_interactive_build_drafts_the_answers_in_a_session(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    runner = FakeRunner([Run(), Run(answers=answers(WHY, STORY))])
    out, _ = env.build(runner, essays=True, interactive=True)
    assert out.status == "built" and out.drafted == 2
    assert [c[0] for c in runner.calls] == ["interactive", "interactive"]
    note = apply.run_note("questions", output=".work/answers.json", resume=RESUME,
                          interactive=True, questions=[ESSAY, CHANGED])  # fmt: skip
    assert runner.prompts[1].endswith("\n\n" + note)  # the prompt's own rounds, at the terminal
    assert WHY in (env.folder() / "answers.md").read_text(encoding="utf-8")


def test_a_rebuild_moves_the_last_answers_aside(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    env.build(FakeRunner([Run(), Run(answers=answers(WHY, STORY))]), essays=True)
    out, _ = env.build(rebuild=True)
    assert out.status == "built"
    assert not (env.folder() / "answers.md").exists()
    assert WHY in (env.folder() / "old-1" / "answers.md").read_text(encoding="utf-8")


# --- the setup survey's templates as the sources ---

TEMPLATE_NOTE = "Follow the applicant's cover letter template `resume/cover_letter_template"
STYLE_NOTE = "Use the applicant's cover letter `resume/cover_letter_template"


def bundled_prompt(name: str) -> str:
    """A bundled prompt as the agent gets it, before the run note."""
    from job_pipeline import prompts

    text = prompts.render(prompts.find(name, None), {"name": "1_Acme_MLEngineer"})
    return text.replace("\r\n", "\n")


def survey(env, letter=None, skip=False) -> Onboarding:
    """A setup survey with an uploaded .docx resume, and a cover letter template (a file name
    and its bytes) or the letter skipped."""
    store = Onboarding(env.tmp / "survey")
    store.save_file(
        "resume", "My CV.docx", write_docx(env.tmp / "cv.docx", ["Ada Survey"]).read_bytes()
    )
    store.answer("titles", ["AI Engineer"])
    if letter:
        store.save_file("cover_letter", *letter)
    elif skip:
        store.skip("cover_letter")
    return store


def test_the_surveys_resume_is_the_packets_source_and_the_notes_say_so(env):
    folder = env.folder()
    seen = []
    copied = Run(during=lambda: seen.append(sorted(p.name for p in (folder / "resume").iterdir())))
    store = survey(env)
    out, _ = env.build(FakeRunner([copied]), survey=store)
    assert out.status == "built", out.message
    assert seen == [["setup-answers.json", "template.docx"]]  # not the resume folder's files
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    assert f"- {apply.sources_line(env.resume, store)}" in notes
    assert not (folder / "resume").exists()


def test_the_surveys_experiences_and_their_files_reach_the_agent(env):
    folder = env.folder()
    seen = []

    def look():
        copied = folder / "resume"
        context = json.loads((copied / "setup-answers.json").read_text(encoding="utf-8"))
        seen.append((sorted(p.name for p in copied.iterdir()), context["experiences"]))

    store = survey(env)
    paper = store.save_attachment("Paper.md", b"# Grasp classifier")
    store.answer("experiences", [{"title": "ML intern", "description": "Built it.",
                                  "files": [paper]}])  # fmt: skip
    out, _ = env.build(FakeRunner([Run(during=look)]), survey=store)
    assert out.status == "built", out.message
    names, experiences = seen[0]
    assert names == sorted([paper["file"], "setup-answers.json", "template.docx"])
    assert experiences[0]["files"] == [{"name": "Paper.md", "file": paper["file"]}]


def test_a_survey_without_a_resume_upload_builds_from_its_experiences(env):
    folder = env.folder()
    seen = []

    def look():
        copied = folder / "resume"
        context = json.loads((copied / "setup-answers.json").read_text(encoding="utf-8"))
        seen.append((sorted(p.name for p in copied.iterdir()), context["experiences"]))

    store = Onboarding(env.tmp / "survey")
    store.skip("resume")
    store.answer("experiences", [{"title": "ML intern, Acme", "description": "Built it."}])
    out, runner = env.build(FakeRunner([Run(during=look)]), survey=store)
    assert out.status == "built", out.message
    names, experiences = seen[0]
    assert names == ["setup-answers.json"]  # no template.docx: the prompt's standard layout
    assert experiences[0]["title"] == "ML intern, Acme"  # what the resume is written from
    assert "No resume was uploaded to copy a style from" in runner.prompts[0]


def test_a_survey_with_a_resume_upload_is_built_as_before(env):
    out, runner = env.build(survey=survey(env))
    assert out.status == "built", out.message
    assert "No resume was uploaded" not in runner.prompts[0]


PROFILE_PROMPT = "Write this job's resume from the applicant's experiences"


def test_a_survey_built_resume_is_written_from_the_profile_experiences(env):
    out, runner = env.build(survey=survey(env))
    assert out.status == "built", out.message
    first = runner.prompts[0]
    assert PROFILE_PROMPT in first
    assert "resume/experiences.json" in first and "resume/setup-answers.json" in first
    # the upload gives the style, and the work the experiences leave out
    assert "an entry only the upload has counts as an experience here" in first
    assert f"Save the result as exactly `{RESUME}`" in first
    assert "profile-resume (bundled" in notes_of(env)
    checked = json.loads((env.folder() / ".checked.json").read_text(encoding="utf-8"))
    assert checked["documents"][0]["prompt"].startswith("profile-resume (bundled")


BULLETS_SECTION = "## The resume-bullets prompt"


def test_a_survey_built_resume_writes_its_bullets_with_the_resume_bullets_prompt(env):
    # the agent can't reach the prompt library, so the build adds the prompt it uses
    out, runner = env.build(survey=survey(env))
    assert out.status == "built", out.message
    first = runner.prompts[0]
    body, rest = first.split(f"\n\n{BULLETS_SECTION}\n\n", 1)
    assert body == bundled_prompt("profile-resume")
    bullets, note = rest.split("\n</resume-bullets_prompt>\n\n", 1)
    assert "<job_description>\njob_description.md" in bullets
    assert note.startswith("## job-pipeline")  # the run note still comes last
    notes = notes_of(env)
    assert "profile-resume (bundled" in notes and "+ resume-bullets (bundled" in notes
    checked = json.loads((env.folder() / ".checked.json").read_text(encoding="utf-8"))
    assert "+ resume-bullets (bundled" in checked["documents"][0]["prompt"]


def test_your_own_resume_bullets_prompt_wins_over_the_bundled_one(env):
    prompts_dir = env.tmp / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "resume-bullets.md").write_text("My bullets for {{job_description}}", "utf-8")
    out, runner = env.build(survey=survey(env), prompts_dir=prompts_dir)
    assert out.status == "built", out.message
    assert "<resume-bullets_prompt>\nMy bullets for job_description.md" in runner.prompts[0]
    assert f"+ resume-bullets ({prompts_dir / 'resume-bullets.md'})" in notes_of(env)


def test_your_own_resume_folder_keeps_the_tailor_resume_prompt(env):
    out, runner = env.build()
    assert out.status == "built", out.message
    assert PROFILE_PROMPT not in runner.prompts[0]
    assert "tailor-resume (bundled" in notes_of(env)


def test_a_resume_folder_build_writes_its_bullets_with_the_resume_bullets_prompt(env):
    # both build paths craft bullets the same way: tailor-resume uses resume-bullets too
    out, runner = env.build()
    assert out.status == "built", out.message
    body, rest = runner.prompts[0].split(f"\n\n{BULLETS_SECTION}\n\n", 1)
    assert body == bundled_prompt("tailor-resume")
    bullets, note = rest.split("\n</resume-bullets_prompt>\n\n", 1)
    assert "<notes>\nEach experience you chose" in bullets and "experiences.md" in bullets
    assert "<job_description>\njob_description.md" in bullets
    assert note.startswith("## job-pipeline")  # the run note still comes last
    assert "tailor-resume (bundled" in notes_of(env)
    assert "+ resume-bullets (bundled" in notes_of(env)


def test_a_resume_prompt_you_set_is_used_for_survey_packets_too(env):
    prompts_dir = env.tmp / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "my-resume.md").write_text("My own resume prompt for {{name}}.", "utf-8")
    prefs = Prefs(resume_prompt="my-resume")
    out, runner = env.build(survey=survey(env), prompts_dir=prompts_dir, prefs=prefs)
    assert out.status == "built", out.message
    assert runner.prompts[0].startswith("My own resume prompt for 1_Acme_MLEngineer.")
    assert apply.resume_prompt(prefs, survey(env)) == "my-resume"


def test_a_profile_resume_still_gets_the_one_page_check(env, rendered):
    counts, _ = rendered
    counts[:] = [2, 1]  # over a page, then fitted
    out, runner = env.build(survey=survey(env))
    assert out.status == "built", out.message
    assert len(runner.prompts) == 2
    assert all(PROFILE_PROMPT in p for p in runner.prompts)
    assert "it runs to 2 pages" in runner.prompts[1]
    assert "resume 1 page after a second run to fit it (Fake)" in notes_of(env)


def test_the_resume_prompt_follows_where_the_sources_come_from(env):
    assert apply.resume_prompt(Prefs(), None) == "tailor-resume"
    assert apply.resume_prompt(Prefs(), survey(env)) == apply.PROFILE_RESUME == "profile-resume"


def test_a_survey_letter_reads_its_cover_letter_upload_as_a_style_guide_only(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, runner = env.build(survey=survey(env, letter=("Mine.md", b"Dear [Company],")))
    assert out.status == "built", out.message
    assert len(runner.prompts) == 2
    assert f"{STYLE_NOTE}.md` as a style guide only" in runner.prompts[1]
    assert TEMPLATE_NOTE not in runner.prompts[1]
    assert STYLE_NOTE not in runner.prompts[0]


def test_a_survey_packets_letter_is_written_with_the_profile_letter_prompt(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    folder = env.folder()
    seen = []
    letter = Run(during=lambda: seen.append(sorted(p.name for p in (folder / "resume").iterdir())))
    out, runner = env.build(FakeRunner([Run(), letter]), survey=survey(env))
    assert out.status == "built", out.message
    profile = bundled_prompt("profile-cover-letter")
    assert runner.prompts[1].startswith(profile + "\n\n## job-pipeline")
    assert not runner.prompts[0].startswith(profile)
    assert seen == [["setup-answers.json", "template.docx"]]  # what the prompt reads
    assert STYLE_NOTE not in runner.prompts[1]  # nothing uploaded: the standard style
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    assert "profile-cover-letter (bundled" in notes


def test_a_resume_folder_packets_letter_keeps_the_cover_letter_prompt(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, runner = env.build()
    assert out.status == "built", out.message
    assert runner.prompts[1].startswith(bundled_prompt("cover-letter") + "\n\n## job-pipeline")


def test_a_configured_letter_prompt_wins_over_the_profile_one(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    prompts_dir = env.tmp / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "my-letter.md").write_text("My own letter prompt", encoding="utf-8")
    prefs = Prefs(letter_prompt="my-letter")
    out, runner = env.build(survey=survey(env), prompts_dir=prompts_dir, prefs=prefs)
    assert out.status == "built", out.message
    assert runner.prompts[1].startswith("My own letter prompt\n\n## job-pipeline")


def test_a_survey_packets_essays_are_drafted_from_its_experiences(env):
    env.posting = Posting(POSTING, [*LETTER_FORM, ESSAY, CHANGED], "describe")
    folder = env.folder()
    seen = []

    def look():
        copied = folder / "resume"
        context = json.loads((copied / "setup-answers.json").read_text(encoding="utf-8"))
        seen.append((sorted(p.name for p in copied.iterdir()), context["experiences"]))

    store = survey(env)
    paper = store.save_attachment("Paper.md", b"# Grasp classifier")
    store.answer("experiences", [{"title": "ML intern", "description": "Built it.",
                                  "files": [paper]}])  # fmt: skip
    runs = [Run(), Run(), Run(answers=answers(WHY, STORY), during=look)]
    out, runner = env.build(FakeRunner(runs), survey=store, essays=True)
    assert out.status == "built", out.message
    profile = bundled_prompt("profile-cover-letter")
    assert runner.prompts[1].startswith(profile + "\n\n## job-pipeline")
    note = apply.run_note(
        "questions",
        output=".work/answers.json",
        resume=RESUME,
        questions=[ESSAY, CHANGED],
        style_only=True,
    )
    assert runner.prompts[2] == f"{profile}\n\n{note}"  # the profile prompt's questions mode
    names, experiences = seen[0]  # what its questions mode reads
    assert names == sorted([paper["file"], "setup-answers.json", "template.docx"])
    assert experiences == [{"title": "ML intern", "description": "Built it.", "links": [],
                            "files": [{"name": "Paper.md", "file": paper["file"]}]}]  # fmt: skip
    notes = notes_of(env)
    assert notes.count("profile-cover-letter (bundled") == 1  # letter and essays, listed once
    assert "- cover-letter (bundled" not in notes
    assert WHY in (folder / "answers.md").read_text(encoding="utf-8")


def test_a_survey_packet_without_experiences_drafts_its_essays_from_the_resume(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    folder = env.folder()
    seen = []
    look = Run(
        answers=answers(WHY, STORY),
        during=lambda: seen.append(
            json.loads((folder / "resume" / "setup-answers.json").read_text(encoding="utf-8"))
        ),
    )
    out, runner = env.build(FakeRunner([Run(), look]), survey=survey(env), essays=True)
    assert out.status == "built", out.message
    assert "experiences" not in seen[0]  # the prompt's "No experiences saved" case
    assert runner.prompts[1].startswith(bundled_prompt("profile-cover-letter") + "\n\n")
    assert f"The resume being sent is `{RESUME}`" in runner.prompts[1]


def test_a_configured_letter_prompt_drafts_a_survey_packets_essays_too(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    prompts_dir = env.tmp / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "my-letter.md").write_text("My own letter prompt", encoding="utf-8")
    prefs = Prefs(letter_prompt="my-letter")
    runs = [Run(), Run(answers=answers(WHY, STORY))]
    out, runner = env.build(
        FakeRunner(runs), survey=survey(env), prompts_dir=prompts_dir, prefs=prefs, essays=True
    )
    assert out.status == "built", out.message
    assert runner.prompts[1].startswith("My own letter prompt\n\n## job-pipeline")
    assert "Write in questions mode" in runner.prompts[1]


def test_a_skipped_cover_letter_runs_no_draft_and_the_letter_uses_the_standard_style(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    store = survey(env, skip=True)
    out, runner = env.build(survey=store)
    assert out.status == "built", out.message
    assert len(runner.prompts) == 2  # resume, letter: no template run between them
    assert all("template mode" not in p for p in runner.prompts)
    assert STYLE_NOTE not in runner.prompts[1]
    assert not (env.tmp / "survey" / "cover_letter.docx").exists()
    assert not out.flags or not any("cover letter template" in f for f in out.flags)
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "cover letter style: the standard style" in notes
    assert "cover letter template" not in notes


def test_a_cover_letter_drafted_before_is_still_followed_as_a_style_guide(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    store = survey(env, skip=True)
    drafted = env.tmp / "survey" / "cover_letter.docx"
    write_docx(drafted, ["Dear [Company],", "Ada Survey"])
    assert store.view()["letter_drafted"] is True
    out, runner = env.build(survey=store)
    assert out.status == "built", out.message
    assert len(runner.prompts) == 2 and f"{STYLE_NOTE}.docx`" in runner.prompts[1]
    assert apply.docx_text(drafted).startswith("Dear [Company],")
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "cover letter style: drafted for you (cover_letter.docx)" in notes


def test_a_template_in_your_own_resume_folder_is_followed_too(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    (env.resume / "cover_letter_template.txt").write_text("Dear [Company],", encoding="utf-8")
    out, runner = env.build()
    assert out.status == "built", out.message
    assert f"{TEMPLATE_NOTE}.txt`" in runner.prompts[1]


# --- redrafting only the essays (--essays-only) ---

LETTER = "1_Acme_MLEngineer_Cover_Letter.docx"
LETTER_ESSAY_FORM = [*LETTER_FORM, ESSAY, CHANGED]
RESUME_REPLY = '```json\n{"uncovered": ["Go experience"], "placeholders": [], "summary": "x"}\n```'
ESSAY_REPLY = '```json\n{"placeholders": ["[product]"], "summary": "Two drafts."}\n```'


def docs(env) -> dict[str, bytes]:
    return {name: (env.folder() / name).read_bytes() for name in (RESUME, LETTER)}


def fail_the_essays(env, failing=None):
    """A first --essays build whose resume and letter pass but whose essay run fails."""
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    failing = Run(returncode=1, err="Error: essays broke") if failing is None else failing
    runs = [Run(("Resume v1",), reply=RESUME_REPLY), Run(("Letter v1",)), failing]
    out, _ = env.build(FakeRunner(runs), essays=True)
    assert out.status == "failed" and env.row()["status"] == "new"
    return out


def test_a_failed_essay_run_says_how_to_retry_just_the_essays(env):
    out = fail_the_essays(env, Run(save=False))
    assert out.message == (
        "the agent didn't save .work/answers.json; `job-pipeline apply 1 --essays-only` "
        "retries just the essays"
    )


def test_essays_only_drafts_the_essays_for_the_documents_the_failed_run_checked(env):
    fail_the_essays(env)
    before = docs(env)
    runner = FakeRunner([Run(answers=answers(WHY, STORY), reply=ESSAY_REPLY)])
    out, _ = env.build(runner, essays_only=True)
    assert out.status == "built", out.message
    assert (out.files, out.drafted) == ([RESUME, LETTER], 2)
    assert len(runner.prompts) == 1 and "Write in questions mode" in runner.prompts[0]
    assert f"The resume being sent is `{RESUME}`" in runner.prompts[0]
    assert docs(env) == before  # reused as they are, never moved aside
    assert not (env.folder() / "old-1").exists()
    assert WHY in (env.folder() / "answers.md").read_text(encoding="utf-8")
    assert (env.row()["status"], env.row()["packet"]) == ("ready", "1_Acme_MLEngineer")
    assert not (env.folder() / ".work").exists() and not (env.folder() / "resume").exists()


def test_essays_only_for_a_survey_packet_drafts_with_the_profile_letter_prompt(env):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    store = survey(env)
    store.answer("experiences", [{"title": "ML intern", "description": "Built it."}])
    failing = Run(returncode=1, err="Error: essays broke")
    runs = [Run(("Resume v1",), reply=RESUME_REPLY), Run(("Letter v1",)), failing]
    out, _ = env.build(FakeRunner(runs), survey=store, essays=True)
    assert out.status == "failed"
    runner = FakeRunner([Run(answers=answers(WHY, STORY), reply=ESSAY_REPLY)])
    out, _ = env.build(runner, survey=store, essays_only=True)
    assert out.status == "built", out.message
    assert len(runner.prompts) == 1
    assert runner.prompts[0].startswith(bundled_prompt("profile-cover-letter") + "\n\n")
    assert "Write in questions mode" in runner.prompts[0]


def _remove_packet(env):
    apply.remove_tree(env.folder())
    with JobDB(env.db_path) as db:
        db.conn.execute("UPDATE jobs SET status = 'new', packet = '' WHERE id = 1")
        db.conn.commit()


def test_essays_only_gives_the_flags_notes_and_answers_of_a_full_essays_build(env):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    runs = [
        Run(("Resume v1",), reply=RESUME_REPLY),
        Run(("Letter v1",)),
        Run(answers=answers(WHY, STORY), reply=ESSAY_REPLY),
    ]
    full, _ = env.build(FakeRunner(runs), essays=True)
    assert full.status == "built", full.message
    folder = env.folder()
    expected = {n: (folder / n).read_text(encoding="utf-8") for n in ("notes.md", "answers.md")}

    _remove_packet(env)
    fail_the_essays(env)
    runner = FakeRunner([Run(answers=answers(WHY, STORY), reply=ESSAY_REPLY)])
    out, _ = env.build(runner, essays_only=True)
    assert out.status == "built", out.message
    assert out.flags == full.flags
    assert "not covered by the resume: Go experience" in out.flags  # from the earlier reply
    assert {n: (folder / n).read_text(encoding="utf-8") for n in expected} == expected


def test_essays_only_on_a_ready_job_moves_only_the_last_answers_and_notes_aside(env):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    env.build(FakeRunner([Run(), Run(), Run(answers=answers("First draft."))]), essays=True)
    before = docs(env)
    out, _ = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert out.status == "built", out.message
    folder = env.folder()
    assert docs(env) == before
    assert sorted(p.name for p in (folder / "old-1").iterdir()) == ["answers.md", "notes.md"]
    assert "First draft." in (folder / "old-1" / "answers.md").read_text(encoding="utf-8")
    assert WHY in (folder / "answers.md").read_text(encoding="utf-8")
    assert env.row()["status"] == "ready"


def test_a_failed_essays_only_run_keeps_the_documents_and_puts_the_answers_back(env):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    env.build(FakeRunner([Run(), Run(), Run(answers=answers("First draft."))]), essays=True)
    folder = env.folder()
    kept = ("answers.md", "notes.md")
    before = docs(env) | {n: (folder / n).read_bytes() for n in kept}
    out, _ = env.build(FakeRunner([Run(save=False)]), essays_only=True)
    assert out.status == "failed" and out.message.startswith("the agent didn't save")
    assert docs(env) | {n: (folder / n).read_bytes() for n in kept} == before
    assert not (folder / "old-1").exists() and env.row()["status"] == "ready"

    out, _ = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert out.status == "built" and docs(env) == {n: before[n] for n in (RESUME, LETTER)}


def test_essays_only_drafts_the_essays_of_a_packet_built_without_them(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    env.build()
    out, runner = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert out.status == "built" and out.drafted == 2 and len(runner.prompts) == 1


def test_a_failed_rebuild_puts_the_record_back_with_the_documents_it_names(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    env.build(FakeRunner([Run(("First",))]))
    out, _ = env.build(FakeRunner([Run(save=False)]), rebuild=True)
    assert out.status == "failed" and (env.folder() / apply.CHECKED).is_file()
    out, _ = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert out.status == "built", out.message
    assert apply.docx_text(env.folder() / RESUME) == "First"


def _no_build(env):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")


def _resume_failed(env):
    _no_build(env)
    env.build(FakeRunner([Run(broken=True)]), essays=True)


def _letter_failed(env):  # the letter was saved, but its run never passed
    _no_build(env)
    env.build(FakeRunner([Run(), Run(returncode=1)]), essays=True)
    assert (env.folder() / LETTER).is_file()


def _left_from_an_older_attempt(env):  # not written by a job-pipeline run that checked it
    _no_build(env)
    write_docx(env.folder() / RESUME, ["Old"])
    write_docx(env.folder() / LETTER, ["Old"])


def _resume_broken_since(env):
    fail_the_essays(env)
    (env.folder() / RESUME).write_text("not a docx", encoding="utf-8")


def _resume_deleted_since(env):
    fail_the_essays(env)
    (env.folder() / RESUME).unlink()


@pytest.mark.parametrize(
    ("setup", "file"),
    [
        (_no_build, RESUME),
        (_resume_failed, RESUME),
        (_letter_failed, LETTER),
        (_left_from_an_older_attempt, RESUME),
        (_resume_broken_since, RESUME),
        (_resume_deleted_since, RESUME),
    ],
)
def test_essays_only_never_reuses_a_document_no_build_checked(env, setup, file):
    setup(env)
    out, runner = env.build(essays_only=True)
    assert (out.status, out.message) == (
        "failed",
        f"{file} isn't a readable document from a build job-pipeline checked, so it can't be "
        "reused: `job-pipeline apply 1 --essays` builds the whole packet",
    )
    assert runner.prompts == [] and env.row()["status"] == "new"
    assert not (env.folder() / "answers.md").exists()


def test_essays_only_on_a_ready_job_without_a_record_points_to_a_rebuild(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    env.build()
    (env.folder() / apply.CHECKED).unlink()  # a packet built before the record was kept
    out, _ = env.build(essays_only=True)
    assert out.status == "failed"
    assert out.message.endswith("`job-pipeline apply 1 --rebuild --essays` builds the whole packet")
    assert env.row()["status"] == "ready"


def test_essays_only_drafts_under_an_ai_rule_and_shows_it(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    env.build()
    env.posting = Posting(POSTING, [*AI_FORM, ESSAY], "describe")  # a rule added since
    out, _ = env.build(essays_only=True)
    assert out.status == "built" and out.drafted == 1
    assert any("rule on applicants using AI" in f for f in out.flags)


@pytest.mark.parametrize(
    ("form", "message"),
    [
        (RESUME_FORM, "the form has no required essay questions to draft"),
        (None, "the application form wasn't read, so there are no essay questions to draft"),
    ],
)
def test_essays_only_without_essay_questions_is_skipped(env, form, message):
    env.build()
    env.posting = Posting(POSTING, form, "describe" if form else "page")
    out, runner = env.build(essays_only=True)
    assert (out.status, out.message) == ("skipped", message)
    assert runner.prompts == [] and (env.folder() / "notes.md").is_file()


def test_an_interactive_essays_only_run_drafts_in_a_session(env):
    fail_the_essays(env)
    runner = FakeRunner([Run(answers=answers(WHY, STORY))])
    out, _ = env.build(runner, essays_only=True, interactive=True)
    assert out.status == "built" and out.drafted == 2
    assert [c[0] for c in runner.calls] == ["interactive"]


@pytest.mark.parametrize("backend", ["claude", "copilot"])
def test_the_runner_gives_each_agent_its_own_clis_environment(monkeypatch, tmp_path, backend):
    """Copilot signs in with a GitHub token claude's allowlist leaves out, so each run gets the
    environment built for its own CLI."""
    monkeypatch.setattr(agent, "WINDOWS", True)  # no sandbox: the env is just the allowlist
    monkeypatch.setattr(agent.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "copilot-sign-in")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-sign-in")
    seen = {}

    def fake_headless(argv, prompt, cwd, log_dir, timeout, env=None):
        seen["headless"] = env
        return RunResult(0, False, "", "")

    def fake_interactive(argv, cwd, env=None):
        seen["interactive"] = env
        return 0

    monkeypatch.setattr(agent, "run_headless", fake_headless)
    monkeypatch.setattr(agent, "run_interactive", fake_interactive)
    runner, spec = apply.Runner(), AgentSpec(backend)
    runner.headless(spec, "Go.", tmp_path, tmp_path / "logs", 60)
    runner.interactive(spec, "Go.", tmp_path)
    want = agent.child_env(backend=backend)
    assert seen == {"headless": want, "interactive": want}
    token = "COPILOT_GITHUB_TOKEN" if backend == "copilot" else "CLAUDE_CODE_OAUTH_TOKEN"
    other = "CLAUDE_CODE_OAUTH_TOKEN" if backend == "copilot" else "COPILOT_GITHUB_TOKEN"
    assert token in want and other not in want


def test_the_private_roots_are_the_servers_own_data_and_env(tmp_path):
    assert apply.private_roots(tmp_path, {}) == (
        tmp_path / "profiles",
        tmp_path / "applications",
        tmp_path / ".env",
        tmp_path / "jobs.db",
        tmp_path / "jobs.db-journal",
        tmp_path / "jobs.db-wal",
        tmp_path / "runs",
        tmp_path / "prefs.yaml",
        tmp_path / "applicant.yaml",
    )
    # an account's environment, as the ui gives each run: its own files, plus the server's
    account = tmp_path / "data" / "profiles" / "abc"
    server = (tmp_path / "data" / "jobs.db", tmp_path / "data" / "runs")
    environ = {
        "JOB_PIPELINE_PROFILES": str(tmp_path / "data" / "profiles"),
        "JOB_PIPELINE_APPLICATIONS": str(account / "applications"),
        "JOB_PIPELINE_DB": str(account / "jobs.db"),
        "JOB_PIPELINE_RUNS": str(account / "runs"),
        "JOB_PIPELINE_PREFS": str(account / "prefs.yaml"),
        "JOB_PIPELINE_APPLICANT": str(account / "applicant.yaml"),
        apply.PRIVATE_VAR: os.pathsep.join([*map(str, server), "", str(account / "runs")]),
    }
    assert apply.private_roots(tmp_path, environ) == (
        tmp_path / "data" / "profiles",
        account / "applications",
        tmp_path / ".env",
        account / "jobs.db",
        account / "jobs.db-journal",
        account / "jobs.db-wal",
        account / "runs",
        account / "prefs.yaml",
        account / "applicant.yaml",
        *server,  # each listed once, the empty entry skipped
    )
    # relative values are the project's, as the CLI reads them
    relative = {"JOB_PIPELINE_DB": "data/j.db", apply.PRIVATE_VAR: "other"}
    roots = apply.private_roots(tmp_path, relative)
    assert tmp_path / "data" / "j.db" in roots and roots[-1] == tmp_path / "other"


def test_the_runner_sandboxes_the_agent_to_read_only_its_packet(monkeypatch, tmp_path):
    """The headless run's sandbox denies the runner's private roots and re-opens only the
    packet it runs in (and the agents' uv cache)."""
    monkeypatch.setattr(agent, "WINDOWS", False)
    monkeypatch.setattr(agent, "LINUX", False)
    monkeypatch.delenv("JOB_PIPELINE_AGENT_SANDBOX", raising=False)
    monkeypatch.setattr(agent, "agent_uv_cache", lambda: tmp_path / "agent-uv")
    monkeypatch.setattr(agent.shutil, "which", lambda name: f"/bin/{name}")
    seen = {}

    def fake_headless(argv, prompt, cwd, log_dir, timeout, env=None):
        seen["argv"] = argv
        return RunResult(0, False, "", "")

    monkeypatch.setattr(agent, "run_headless", fake_headless)
    profiles, packet = tmp_path / "profiles", tmp_path / "profiles" / "a" / "applications" / "1_x"
    apply.Runner((profiles,)).headless(AgentSpec("claude"), "Go.", packet, tmp_path / "logs", 60)
    argv = seen["argv"]
    files = json.loads(argv[argv.index("--settings") + 1])["sandbox"]["filesystem"]
    assert str(profiles.resolve()) in files["denyRead"]
    assert files["allowRead"] == [str(tmp_path / "agent-uv"), str(packet.resolve())]


# ---------------------------------------------------------------- one-page check


@pytest.fixture
def rendered(monkeypatch):
    """pages.EXPORTERS faked: each render takes the next page count (1 when none are left,
    and None is an export that fails) and records the text of the copy it was given."""
    from pypdf import PdfWriter

    from job_pipeline import pages

    counts, seen = [], []

    def export(src, out):
        seen.append(apply.docx_text(src))
        writer = PdfWriter()
        count = counts.pop(0) if counts else 1
        if count is None:
            raise pages.ExportError("crashed")
        for _ in range(count):
            writer.add_blank_page(612, 792)
        pdf = out / "rendered.pdf"
        with pdf.open("wb") as f:
            writer.write(f)
        return pdf

    monkeypatch.setattr(pages, "EXPORTERS", {"Fake": export})
    return counts, seen


def notes_of(env) -> str:
    return (env.folder() / "notes.md").read_text(encoding="utf-8")


def test_a_one_page_resume_passes_the_check_in_one_run(env, rendered):
    counts, seen = rendered
    out, runner = env.build()
    assert out.status == "built", out.message
    assert len(runner.calls) == 1 and seen == ["Jane Doe\nBuilt agents at Acme."]
    assert not any("page" in f for f in out.flags)
    assert "- One-page check: resume 1 page (Fake)" in notes_of(env)


def test_a_resume_over_one_page_gets_a_second_run_to_fit_it(env, rendered):
    counts, seen = rendered
    counts += [2, 1]
    fitted = Run(paragraphs=("Jane Doe", "Shorter."), reply="Trimmed two bullets.")
    out, runner = env.build(FakeRunner([Run(), fitted]))
    assert out.status == "built", out.message
    assert [c[0] for c in runner.calls] == ["headless", "headless"]
    assert seen == ["Jane Doe\nBuilt agents at Acme.", "Jane Doe\nShorter."]  # rendered again
    fit_note = apply.run_note("resume", output=RESUME, pages=2)
    assert runner.prompts[1].endswith("\n\n" + fit_note)
    assert f"`{RESUME}` is already saved" in fit_note and "runs to 2 pages" in fit_note
    assert runner.logs[1] == env.folder() / ".work" / "resume-fit"
    assert not any("page" in f for f in out.flags)
    notes = notes_of(env)
    assert "- One-page check: resume 1 page after a second run to fit it (Fake)" in notes
    assert "### Resume (second run to fit it)\n\nTrimmed two bullets." in notes
    assert apply.docx_text(env.folder() / RESUME) == "Jane Doe\nShorter."


def codex_runs(monkeypatch, tmp_path, *runs) -> tuple[apply.Runner, FakeRunner]:
    """apply's own Runner on an OpenAI key, whose codex process is faked: each run plays the next
    Run and says so in the events Codex writes."""
    played = FakeRunner(list(runs))

    def run_headless(argv, prompt, cwd, log_dir, timeout, env):
        res = played.headless(AgentSpec("codex"), prompt, cwd, log_dir, timeout)
        done = {"type": "item.completed", "item": {"type": "agent_message", "text": res.out}}
        used = {"type": "turn.completed", "usage": {"input_tokens": 10**6, "output_tokens": 0}}
        failed = {"type": "turn.failed", "error": {"message": res.err}}
        events = [failed] if res.returncode else [done, used]
        out, err, tokens = codex_agent.read_events("\n".join(map(json.dumps, events)))
        return RunResult(res.returncode, False, out, err, None, tokens)

    monkeypatch.setattr(agent, "headless_argv", lambda *a, **kw: ["codex"])
    monkeypatch.setattr(agent, "run_env", lambda *a: contextlib.nullcontext({}))
    monkeypatch.setattr(agent, "run_headless", run_headless)
    spend = AgentSpend(Ledger(tmp_path / "ledger.jsonl"), "openai-api")
    return apply.Runner(spend=spend), played


def test_a_codex_build_gets_the_one_page_check_and_the_essays_as_claudes_does(
    env, rendered, monkeypatch, tmp_path
):
    counts, _ = rendered
    counts += [2, 1]
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    reply = '```json\n{"placeholders": ["[product]"], "summary": "Two drafts."}\n```'
    fitted = Run(paragraphs=("Jane Doe", "Shorter."))
    essays = Run(answers=answers(WHY, STORY), reply=reply)
    runner, played = codex_runs(monkeypatch, tmp_path, Run(), fitted, essays)
    out, _ = env.build(runner, agent="codex", essays=True)
    assert out.status == "built", out.message
    assert [log.name for log in played.logs] == ["resume", "resume-fit", "questions"]
    assert "resume 1 page after a second run to fit it" in notes_of(env)
    assert out.drafted == 2 and "answers.md has blanks to fill: [product]" in out.flags
    assert runner.spend.ledger.spent("openai-api", 3600) == 3  # each run's million tokens in


def gemini_runs(monkeypatch, tmp_path, *runs) -> tuple[apply.Runner, FakeRunner]:
    """apply's own Runner on a Gemini key, whose gemini process is faked: each run plays the next
    Run and says so in the events Gemini CLI writes."""
    played = FakeRunner(list(runs))

    def run_headless(argv, prompt, cwd, log_dir, timeout, env):
        assert not list(cwd.glob("[!.]*"))  # it starts in a folder of its own
        packet = log_dir.parent.parent
        res = played.headless(AgentSpec("gemini"), prompt, packet, log_dir, timeout)
        stats = {"input_tokens": 10**6, "output_tokens": 0, "total_tokens": 10**6}
        ended = {"type": "result", "status": "success", "stats": stats}
        if res.returncode:
            ended |= {"status": "error", "error": {"message": res.err}, "stats": {}}
        events = [{"type": "message", "role": "assistant", "content": res.out}, ended]
        out = "\n".join(map(json.dumps, events))
        return RunResult(res.returncode, False, out, "")

    monkeypatch.setattr(gemini_agent, "check", lambda: None)
    monkeypatch.setattr(agent, "run_headless", run_headless)
    monkeypatch.setattr(agent, "agent_uv_cache", lambda: tmp_path / "cache" / "agent-uv")
    spend = AgentSpend(Ledger(tmp_path / "ledger.jsonl"), "gemini-api")
    return apply.Runner(spend=spend), played


def test_a_gemini_build_gets_the_one_page_check_and_the_essays_as_claudes_does(
    env, rendered, monkeypatch, tmp_path
):
    counts, _ = rendered
    counts += [2, 1]
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    reply = '```json\n{"placeholders": ["[product]"], "summary": "Two drafts."}\n```'
    fitted = Run(paragraphs=("Jane Doe", "Shorter."))
    essays = Run(answers=answers(WHY, STORY), reply=reply)
    runner, played = gemini_runs(monkeypatch, tmp_path, Run(), fitted, essays)
    out, _ = env.build(runner, agent="gemini", essays=True)
    assert out.status == "built", out.message
    assert [log.name for log in played.logs] == ["resume", "resume-fit", "questions"]
    assert "resume 1 page after a second run to fit it" in notes_of(env)
    assert out.drafted == 2 and "answers.md has blanks to fill: [product]" in out.flags
    assert runner.spend.ledger.spent("gemini-api", 3600) == 4.5  # each run's million tokens in


def test_a_refused_gemini_key_points_to_the_profile(env, monkeypatch, tmp_path):
    refused = Run(save=False, returncode=1, err="[API Error: API key not valid. Please pass it]")
    runner, _ = gemini_runs(monkeypatch, tmp_path, refused)
    out, _ = env.build(runner, agent="gemini")
    assert out.status == "failed" and "Google refused your key" in out.message
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in out.message


def test_a_refused_openai_key_points_to_the_profile(env, monkeypatch, tmp_path):
    refused = Run(save=False, returncode=1, err="unexpected status 401 Unauthorized")
    runner, _ = codex_runs(monkeypatch, tmp_path, refused)
    out, _ = env.build(runner, agent="codex")
    assert out.status == "failed" and "OpenAI refused your key" in out.message
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in out.message


def test_a_fitting_run_keeps_the_build_runs_review_notes(env, rendered):
    """The fitting run's closing JSON adds to the build run's, never replaces it: the
    uncovered requirements and blanks either run reports are flagged once each."""
    counts, _ = rendered
    counts += [2, 1]
    built = (
        'Tailored it.\n```json\n{"output": "x", "questions": [], '
        '"uncovered": ["Go experience", "Kubernetes"], "placeholders": ["[GPA]"], '
        '"summary": "Led with agents."}\n```'
    )
    fitted = (
        'Trimmed.\n```json\n{"output": "x", "questions": [], '
        '"uncovered": ["Kubernetes", "Rust"], "placeholders": ["gpa", "[Start Date]"], '
        '"summary": "Cut two bullets."}\n```'
    )
    out, runner = env.build(FakeRunner([Run(reply=built), Run(reply=fitted)]))
    assert out.status == "built", out.message
    assert len(runner.calls) == 2
    assert out.flags == [
        "the agent reports blanks in the resume: [GPA], [Start Date]",
        "not covered by the resume: Go experience",
        "not covered by the resume: Kubernetes",
        "not covered by the resume: Rust",
    ]


def test_a_resume_still_over_after_the_fitting_run_is_flagged(env, rendered):
    counts, _ = rendered
    counts += [3, 2]
    out, runner = env.build()
    assert out.status == "built", out.message
    assert len(runner.calls) == 2  # one fitting run, no more
    assert f"{RESUME} runs to 2 pages even after a run to fit it: trim it to one page" in " ".join(
        out.flags
    )
    assert "- One-page check: resume 2 pages after a second run to fit it (Fake)" in notes_of(env)


def test_a_fitting_run_that_breaks_the_resume_fails_the_build(env, rendered):
    rendered[0].append(2)
    out, _ = env.build(FakeRunner([Run(), Run(broken=True)]))
    assert out.status == "failed" and f"{RESUME} isn't a readable Word file" in out.message


def test_a_fitting_run_that_leaves_the_resume_as_it_was_is_checked_again(env, rendered):
    counts, seen = rendered
    counts += [2, 2]
    out, runner = env.build(FakeRunner([Run(), Run(save=False)]))
    assert out.status == "built", out.message
    assert len(seen) == 2 and any("runs to 2 pages" in f for f in out.flags)


@pytest.fixture
def spaces(monkeypatch, rendered):
    """The inches each render in turn leaves empty (0 when none are left)."""
    from job_pipeline import pages

    left = []
    monkeypatch.setattr(pages, "pdf_space", lambda pdf, margin=None: left.pop(0) if left else 0.0)
    return left


def test_a_resume_that_leaves_much_of_its_page_empty_gets_a_run_to_fill_it(env, rendered, spaces):
    spaces += [3.8, 0.2]
    fuller = Run(paragraphs=("Jane Doe", "Built agents at Acme.", "More."), reply="Added one.")
    out, runner = env.build(FakeRunner([Run(), fuller]))
    assert out.status == "built", out.message
    note = apply.run_note("resume", output=RESUME, pages=1, space=3.8)
    assert runner.prompts[1].endswith("\n\n" + note)
    assert "about 3.8 inches empty" in note and "Add 20 lines" in note
    assert runner.logs[1] == env.folder() / ".work" / "resume-fill"
    assert apply.docx_text(env.folder() / RESUME).endswith("More.")
    assert not any("page" in f for f in out.flags)
    assert "resume 1 page after a second run to fill it (Fake)" in notes_of(env)


def test_a_filled_resume_that_runs_over_is_fitted(env, rendered, spaces):
    rendered[0][:] = [1, 2, 1]
    spaces += [3.8, 0, 0.1]
    runs = [Run(), Run(reply="Filled."), Run(paragraphs=("Jane Doe", "Fits."), reply="Cut.")]
    out, runner = env.build(FakeRunner(runs))
    assert out.status == "built", out.message
    assert len(runner.calls) == 3 and not any("page" in f for f in out.flags)
    assert apply.docx_text(env.folder() / RESUME) == "Jane Doe\nFits."
    assert "Filled.\n\nCut." in notes_of(env)


@pytest.mark.parametrize(
    "counts, later",
    [
        ([1, 2, 2], [Run(paragraphs=("Too long",), reply="Bad.")] * 2),  # over, even once fitted
        ([1, None], [Run(paragraphs=("Unknown",), reply="Bad.")]),  # can't be measured
        ([1], [Run(returncode=1, err="crashed")]),
        ([1], [Run(broken=True, reply="Bad.")]),
    ],
)
def test_a_fill_that_goes_wrong_keeps_the_page_that_fitted(env, rendered, spaces, counts, later):
    rendered[0][:] = counts
    spaces += [3.8]
    out, _ = env.build(FakeRunner([Run(), *later]))
    assert out.status == "built", out.message
    assert apply.docx_text(env.folder() / RESUME) == "Jane Doe\nBuilt agents at Acme."
    assert any("leaves about 3.8 inches of its page empty" in f for f in out.flags)
    assert "Bad." not in notes_of(env)


def test_a_resume_cut_too_far_to_fit_is_filled_again(env, rendered, spaces):
    rendered[0][:] = [2, 1, 1]
    spaces += [0, 2.0, 0.1]
    out, runner = env.build(FakeRunner([Run(), Run(), Run()]))
    assert out.status == "built", out.message
    assert len(runner.calls) == 3
    assert "resume 1 page after 2 more runs to fit and fill it (Fake)" in notes_of(env)


def more(n: int) -> Run:
    return Run(paragraphs=("Jane Doe", *["Built agents at Acme."] * n), reply=f"Now {n}.")


def test_a_page_still_short_after_one_fill_is_filled_again(env, rendered, spaces):
    spaces += [3.8, 1.5, 0.2]
    out, runner = env.build(FakeRunner([Run(), more(2), more(3)]))
    assert out.status == "built", out.message
    assert [log.name for log in runner.logs] == ["resume", "resume-fill", "resume-fill2"]
    assert "about 1.5 inches empty" in runner.prompts[2]
    assert apply.docx_text(env.folder() / RESUME).count("Acme") == 3
    assert not any("page" in f for f in out.flags)


def test_filling_stops_once_the_sources_hold_nothing_more(env, rendered, spaces):
    spaces += [3.8, 3.8]
    out, runner = env.build(FakeRunner([Run(), Run(save=False)]))
    assert out.status == "built", out.message
    assert len(runner.calls) == 2
    assert any("leaves about 3.8 inches of its page empty" in f for f in out.flags)


def test_the_fullest_page_that_fitted_is_kept(env, rendered, spaces):
    spaces += [3.8, 0.9, 1.4, 2.0]
    out, runner = env.build(FakeRunner([Run(), more(4), more(3), more(2)]))
    assert out.status == "built", out.message
    assert len(runner.calls) == 1 + apply.MAX_FILLS
    assert apply.docx_text(env.folder() / RESUME).count("Acme") == 4
    assert "Now 4." in notes_of(env) and "Now 2." not in notes_of(env)


@pytest.fixture
def margins_are(monkeypatch):
    """Stands in for margins.py's file work: the margins a test's plain .docx doesn't hold."""
    from job_pipeline import margins

    held = [(0.5, 0.5)]
    monkeypatch.setattr(margins, "read", lambda docx: held[-1])
    monkeypatch.setattr(margins, "write", lambda docx, to: held.append(to))
    return held


def test_wider_margins_take_up_what_the_fills_leave(env, rendered, spaces, margins_are):
    spaces += [3.8, 0.55, 0.55, 0.15]
    out, runner = env.build(FakeRunner([Run(), more(2), Run(save=False)]))
    assert out.status == "built", out.message
    assert margins_are[-1] == pytest.approx((0.7, 0.7))
    assert not any("page" in f for f in out.flags)


def test_narrower_margins_fit_a_page_before_any_run_does(env, rendered, spaces, margins_are):
    margins_are[:] = [(0.85, 0.85)]
    rendered[0][:] = [2, 1]
    out, runner = env.build(FakeRunner([Run()]))
    assert out.status == "built", out.message
    assert len(runner.calls) == 1 and margins_are[-1] == (0.5, 0.5)


def test_a_fitting_run_is_told_how_many_lines_run_over():
    note = apply.run_note("resume", output=RESUME, pages=2, lines=3)
    assert "runs to 2 pages, with 3 printed lines on the last." in note
    assert "printed line" not in apply.run_note("resume", output=RESUME, pages=3, lines=3)


@pytest.mark.parametrize("count, space", [(2, 0), (1, 4.0)])
def test_a_resume_in_a_font_with_no_match_is_flagged_and_never_cut_or_filled(
    env, rendered, spaces, margins_are, monkeypatch, count, space
):
    from job_pipeline import pages

    real = pages.count
    monkeypatch.setattr(
        pages, "count", lambda docx: dataclasses.replace(real(docx), unmatched=("Optima",))
    )
    margins_are[:] = [(0.6, 0.6)]
    rendered[0][:] = [count]
    spaces += [space]
    out, runner = env.build(FakeRunner([Run()]))
    assert out.status == "built", out.message
    assert len(runner.calls) == 1 and margins_are == [(0.6, 0.6)]
    [flag] = [f for f in out.flags if "Optima" in f]
    assert "couldn't be checked" in flag and "open it in Word" in flag
    assert "a guess without Optima" in notes_of(env)


def test_a_revision_is_never_filled(env, rendered, spaces):
    built(env)
    spaces[:] = [4.0]
    out, runner = revise(env, "resume", "Make it much shorter")
    assert out.status == "revised", out.message
    assert len(runner.calls) == 1 and not out.flags


def test_with_no_pdf_exporter_the_check_is_skipped_and_noted(env):
    out, runner = env.build()  # conftest leaves no exporter
    assert out.status == "built", out.message
    assert len(runner.calls) == 1 and not any("page" in f for f in out.flags)
    assert "- One-page check: resume skipped (no PDF exporter found: install LibreOffice" in (
        notes_of(env)
    )


def test_an_export_that_fails_skips_the_check_and_says_why(env, monkeypatch):
    from job_pipeline import pages

    def crash(src, out):
        raise pages.ExportError("crashed")

    monkeypatch.setattr(pages, "EXPORTERS", {"Fake": crash})
    out, runner = env.build()
    assert out.status == "built", out.message
    assert len(runner.calls) == 1
    assert "- One-page check: resume skipped (Fake: crashed)" in notes_of(env)


UNCONFIRMED = (
    f"{RESUME} ran to 2 pages, and the page check after a run to fit it failed: make sure it "
    "fits on one page before you send it"
)


def test_a_build_whose_second_page_check_fails_says_the_resume_ran_over(env, rendered):
    counts, seen = rendered
    counts += [2, None]
    out, runner = env.build()
    assert out.status == "built", out.message
    assert len(runner.calls) == 2 and len(seen) == 2
    assert out.flags == [UNCONFIRMED]
    notes = notes_of(env)
    assert f"- {UNCONFIRMED}\n" in notes
    assert (
        "- One-page check: resume 2 pages, then skipped after a second run to fit it "
        "(Fake: crashed)"
    ) in notes


def test_a_revision_whose_second_page_check_fails_says_the_resume_ran_over(env, rendered):
    built(env)
    rendered[0][:] = [2, None]
    out, runner = revise(env, "resume", "Add the Acme project")
    assert out.status == "revised", out.message
    assert len(runner.calls) == 2
    assert out.flags == [UNCONFIRMED]
    assert f"  - {UNCONFIRMED}\n" in notes_of(env).split("## Revisions")[1]


def test_a_build_or_revision_whose_first_page_check_fails_flags_nothing(env, rendered):
    counts, _ = rendered
    counts += [None]
    out, runner = env.build()
    assert out.status == "built", out.message
    assert len(runner.calls) == 1 and not out.flags
    assert "- One-page check: resume skipped (Fake: crashed)" in notes_of(env)
    counts += [None]
    out, runner = revise(env, "resume", "Shorter")
    assert out.status == "revised", out.message
    assert len(runner.calls) == 1 and not out.flags


def test_the_cover_letter_is_checked_and_fitted_too(env, rendered):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    counts, _ = rendered
    counts += [1, 2, 1]  # resume, letter, fitted letter
    out, runner = env.build()
    assert out.status == "built", out.message
    letter = "1_Acme_MLEngineer_Cover_Letter.docx"
    assert len(runner.calls) == 3
    assert runner.prompts[2].endswith("\n\n" + apply.run_note(
        "letter", output=letter, resume=RESUME, pages=2
    ))  # fmt: skip
    assert runner.logs[2] == env.folder() / ".work" / "letter-fit"
    assert (
        "- One-page check: resume 1 page (Fake); cover letter 1 page after a second run to fit "
        "it (Fake)"
    ) in notes_of(env)


def test_an_interactive_build_flags_a_long_resume_without_another_session(env, rendered):
    rendered[0].append(2)
    out, runner = env.build(interactive=True)
    assert out.status == "built", out.message
    assert [c[0] for c in runner.calls] == ["interactive"]
    assert f"{RESUME} runs to 2 pages: trim it to one page" in " ".join(out.flags)


def test_the_run_note_leaves_pdf_export_to_job_pipeline(env):
    note = apply.run_note("resume", output=RESUME)
    for word in ("PowerShell", "powershell", "pwsh", "soffice", "LibreOffice"):
        assert word not in note
    assert "job-pipeline renders the saved file to PDF and counts its pages" in note


def test_the_bundled_prompts_no_longer_ask_for_powershell_or_libreoffice():
    from job_pipeline import prompts

    for name in ("tailor-resume", "profile-resume", "cover-letter"):
        text = prompts.find(name, None).path.read_text(encoding="utf-8")
        for word in ("PowerShell", "soffice", "Word.Application", "SaveAs2"):
            assert word not in text, (name, word)


def test_essays_only_keeps_the_one_page_check_of_the_build_it_reuses(env, rendered):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    counts, _ = rendered

    def build(essay_run):
        counts[:] = [2, 2, 1]  # the resume stays over after its fitting run; the letter fits
        documents = [Run(reply="Resume v1."), Run(reply="Fitted."), Run()]  # resume, fit, letter
        return env.build(FakeRunner([*documents, essay_run]), essays=True)[0]

    full = build(Run(answers=answers(WHY, STORY)))
    assert full.status == "built", full.message
    expected = notes_of(env)
    assert "### Resume (second run to fit it)\n\nFitted." in expected

    _remove_packet(env)
    assert build(Run(returncode=1, err="Error: essays broke")).status == "failed"
    out, runner = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert out.status == "built", out.message
    assert len(runner.prompts) == 1 and not counts  # nothing rendered again
    assert out.flags == full.flags and any("runs to 2 pages" in f for f in out.flags)
    assert notes_of(env) == expected


def test_the_page_check_runs_outside_a_sandboxed_agent(env, rendered, monkeypatch):
    """LibreOffice can't start in Claude Code's Linux sandbox, so the check never runs in the
    agent's shell: job-pipeline renders the file itself, sandbox on or off."""
    monkeypatch.setenv(agent.SANDBOX_VAR, "on")
    counts, seen = rendered
    counts += [2, 1]
    out, runner = env.build()
    assert out.status == "built", out.message
    assert len(seen) == 2 and len(runner.calls) == 2
    assert "- One-page check: resume 1 page after a second run to fit it (Fake)" in notes_of(env)


# --- a run the page started: what it is doing, and the questions it asks ---


@dataclass
class FakeProgress:
    """Plays progress.FileProgress: records each step and result, and answers each question
    round with the next of answers (None: the person skipped them)."""

    can_ask: bool = True
    answers: list = field(default_factory=list)
    steps: list[tuple[int, str]] = field(default_factory=list)
    asked: list[tuple[int, str, list[str]]] = field(default_factory=list)
    results: list[tuple[int, str, str]] = field(default_factory=list)

    def step(self, job_id, text):
        self.steps.append((job_id, text))

    def ask(self, job_id, kind, questions):
        self.asked.append((job_id, kind, list(questions)))
        return self.answers.pop(0) if self.answers else None

    def finished(self, job_id, state, message=""):
        self.results.append((job_id, state, message))


def asks(folder: Path, *questions: str):
    """What a run does that saves questions for the applicant, as the run note says."""

    def write():
        path = folder / apply.QUESTIONS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"questions": list(questions)}), encoding="utf-8")

    return write


def test_a_build_reports_each_step_as_it_goes(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    seen = FakeProgress(can_ask=False)
    out, _ = env.build(progress=seen)
    assert out.status == "built", out.message
    assert [text for _, text in seen.steps] == [
        "Reading the posting",
        "Tailoring your resume",
        "Writing your cover letter",
        "Checking your packet",
    ]
    assert {job for job, _ in seen.steps} == {1}


def test_a_run_that_can_ask_is_told_how(env):
    out, runner = env.build(progress=FakeProgress())
    assert out.status == "built", out.message
    assert f"save your questions as exactly `{apply.QUESTIONS_FILE}`" in runner.prompts[0]
    assert len(runner.prompts) == 1  # it had nothing to ask: one run


def test_questions_the_agent_saves_are_asked_and_the_resume_written_with_the_answers(env):
    first = Run(save=False, during=asks(env.folder(), "Did you lead the team?"))
    seen = FakeProgress(answers=[["Yes, four people"]])
    out, runner = env.build(FakeRunner([first, Run()]), progress=seen)
    assert out.status == "built", out.message
    assert seen.asked == [(1, "resume", ["Did you lead the team?"])]
    assert len(runner.prompts) == 2
    assert "1. Did you lead the team?\n   Answer: Yes, four people" in runner.prompts[1]
    assert "questions.json" not in runner.prompts[1]
    assert not any("without your answers" in f for f in out.flags)


class LostServerProgress(FakeProgress):
    """A FileProgress whose server stopped while it waited for its slot back."""

    def ask(self, job_id, kind, questions):
        super().ask(job_id, kind, questions)
        raise progress_module.ServerGone("the server stopped")


def test_a_run_that_lost_its_server_while_asking_ends_the_job_as_failed(env):
    first = Run(save=False, during=asks(env.folder(), "Did you lead the team?"))
    seen = LostServerProgress()
    out, runner = env.build(FakeRunner([first, Run()]), progress=seen)
    assert out.status == "failed"
    assert "ui server stopped" in out.message
    assert len(runner.prompts) == 1  # the agent didn't run again with nobody watching


def listing(*questions: str) -> str:
    """A reply that wrote the document and listed its questions in the closing JSON instead
    of saving them in QUESTIONS_FILE."""
    found = {"output": "x", "questions": list(questions), "uncovered": [], "placeholders": []}
    return f"Built it.\n```json\n{json.dumps(found)}\n```"


def test_questions_the_agent_only_lists_in_its_reply_are_asked_too(env):
    first = Run(reply=listing("Any AWS exposure?", "Did the team run Scrum?"))
    seen = FakeProgress(answers=[["S3 in a class project", "Yes"]])
    out, runner = env.build(FakeRunner([first, Run()]), progress=seen)
    assert out.status == "built", out.message
    assert seen.asked == [(1, "resume", ["Any AWS exposure?", "Did the team run Scrum?"])]
    assert len(runner.prompts) == 2  # the resume is written again with the answers
    assert "1. Any AWS exposure?\n   Answer: S3 in a class project" in runner.prompts[1]
    assert not any(f.startswith("would have asked") for f in out.flags)


def test_questions_listed_in_the_reply_and_skipped_are_flagged_once(env):
    first = Run(reply=listing("Any AWS exposure?"))
    out, runner = env.build(FakeRunner([first, Run()]), progress=FakeProgress(answers=[None]))
    assert out.status == "built", out.message
    assert "chose not to answer" in runner.prompts[1]
    assert any("resume was written without your answers" in f for f in out.flags)


def test_skipped_questions_write_the_resume_without_them_and_flag_it(env):
    first = Run(save=False, during=asks(env.folder(), "Did you lead the team?"))
    out, runner = env.build(FakeRunner([first, Run()]), progress=FakeProgress(answers=[None]))
    assert out.status == "built", out.message
    assert "chose not to answer" in runner.prompts[1]
    assert any("resume was written without your answers" in f for f in out.flags)


def test_the_essays_can_ask_too(env):
    env.posting = Posting(POSTING, [*RESUME_FORM, ESSAY], "describe")
    stories = Run(save=False, during=asks(env.folder(), "Which project shows why Acme?"))
    seen = FakeProgress(answers=[["The agents demo"]])
    runs = [Run(), stories, Run(answers=answers(WHY))]
    out, runner = env.build(FakeRunner(runs), progress=seen, essays=True)
    assert out.status == "built", out.message
    assert seen.asked == [(1, "questions", ["Which project shows why Acme?"])]
    assert "Answer: The agents demo" in runner.prompts[2]
    assert out.drafted == 1


def test_a_build_from_the_terminal_never_asks_through_the_page(env):
    out, runner = env.build()
    assert out.status == "built", out.message
    assert "don't ask or wait" in runner.prompts[0]
    assert "questions.json" not in runner.prompts[0]


# --- revising a built packet's documents from the review ---


def built(env, form=LETTER_FORM, **opts):
    env.posting = Posting(POSTING, form, "describe")
    out, _ = env.build(**opts)
    assert out.status == "built", out.message
    return env.row()


def revise(env, piece, request, runner=None, progress=None, survey=None):
    runner = FakeRunner() if runner is None else runner
    with JobDB(env.db_path, create=False) as db:
        out = apply.revise(
            db,
            db.get(1),
            piece,
            request,
            prefs=Prefs(),
            applications=env.apps,
            resume_dir=env.resume,
            prompts_dir=None,
            opts=apply.Options(AgentSpec("claude"), progress=progress),
            runner=runner,
            today=date(2026, 11, 21),
            survey=survey,
        )
    return out, runner


def test_a_build_names_the_documents_after_the_applicant(env):
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, runner = env.build(person="Alex Rivera")
    assert out.status == "built", out.message
    assert out.packet == "1_Acme_MLEngineer"  # the folder keeps the job's name
    assert out.files == ["Alex_Rivera_Resume.docx", "Alex_Rivera_Cover_Letter.docx"]
    assert "Save the result as exactly `Alex_Rivera_Resume.docx`" in runner.prompts[0]
    assert "The resume being sent is `Alex_Rivera_Resume.docx`" in runner.prompts[1]
    assert sorted(p.name for p in env.folder().glob("*.docx")) == [
        "Alex_Rivera_Cover_Letter.docx",
        "Alex_Rivera_Resume.docx",
    ]


def test_a_rebuild_of_an_old_packet_renames_its_documents_after_the_applicant(env):
    built(env)  # built before the applicant's name was known: 1_Acme_MLEngineer_Resume.docx
    out, _ = env.build(person="Jane Doe", rebuild=True)
    assert out.status == "built", out.message
    assert out.files == ["Jane_Doe_Resume.docx", "Jane_Doe_Cover_Letter.docx"]
    assert not (env.folder() / RESUME).exists()
    assert (env.folder() / "old-1" / RESUME).is_file()


def test_essays_only_reuses_an_old_packets_documents_by_their_names(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    env.build()
    out, runner = env.build(
        FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True, person="Jane Doe"
    )
    assert out.status == "built", out.message
    assert out.files[0] == RESUME
    assert f"The resume being sent is `{RESUME}`" in runner.prompts[0]


def test_revising_a_packet_named_after_the_applicant(env):
    built(env, person="Jane Doe")
    out, runner = revise(env, "letter", "Warmer")
    assert out.status == "revised", out.message
    assert out.files == ["Jane_Doe_Cover_Letter.docx"]
    assert "The resume being sent is `Jane_Doe_Resume.docx`" in runner.prompts[0]


def test_revising_the_resume_runs_the_resume_prompt_on_the_saved_file(env):
    built(env)
    seen = FakeProgress()
    runner = FakeRunner([Run(("Jane Doe", "Acme first."))])
    out, runner = revise(env, "resume", "Lead with the Acme project", runner, progress=seen)
    assert (out.status, out.message) == ("revised", "")
    folder = env.folder()
    assert apply.docx_text(folder / RESUME) == "Jane Doe\nAcme first."
    assert "Lead with the Acme project" in runner.prompts[0]
    assert f"`{RESUME}` is already saved" in runner.prompts[0]
    assert "questions.json" not in runner.prompts[0]  # the request is the input: no asking
    assert seen.steps == [(1, "Revising your resume")]
    assert not (folder / "resume").exists() and not (folder / ".work").exists()
    assert not (folder / ".lock").exists()
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    assert "## Revisions\n\n- 2026-11-21 resume: Lead with the Acme project\n" in notes
    assert env.row()["status"] == "ready"


def test_revising_a_survey_packets_resume_uses_the_prompt_that_wrote_it(env):
    store = survey(env)
    built(env, survey=store)
    out, runner = revise(env, "resume", "Shorter", survey=store)
    assert out.status == "revised", out.message
    assert PROFILE_PROMPT in runner.prompts[0]


def test_revising_a_survey_packets_letter_uses_the_prompt_that_wrote_it(env):
    store = survey(env, skip=True)
    built(env, survey=store)
    out, runner = revise(env, "letter", "Warmer", survey=store)
    assert out.status == "revised", out.message
    assert runner.prompts[0].startswith(bundled_prompt("profile-cover-letter"))


def test_revising_the_cover_letter_uses_the_letter_prompt(env):
    built(env)
    out, runner = revise(env, "letter", "Warmer opening", FakeRunner([Run(("Dear Acme",))]))
    assert out.status == "revised", out.message
    letter = env.folder() / "1_Acme_MLEngineer_Cover_Letter.docx"
    assert apply.docx_text(letter) == "Dear Acme"
    assert "Save the result as exactly `1_Acme_MLEngineer_Cover_Letter.docx`" in runner.prompts[0]


def test_a_failed_revision_keeps_the_document_as_it_was(env):
    built(env)
    before = (env.folder() / RESUME).read_bytes()
    out, _ = revise(env, "resume", "Shorter", FakeRunner([Run(broken=True)]))
    assert out.status == "failed" and "isn't a readable Word file" in out.message
    assert (env.folder() / RESUME).read_bytes() == before
    assert not (env.folder() / ".lock").exists()


@pytest.mark.parametrize("when", ["before", "during"])
def test_an_applied_jobs_packet_is_not_revised(env, when):
    built(env)
    folder = env.folder()

    def packet():
        return {
            p.relative_to(folder).as_posix(): p.read_bytes()
            for p in folder.rglob("*")
            if p.is_file()
        }

    def mark_applied():
        with JobDB(env.db_path, create=False) as db, db.write():
            db.set_fields(1, status="applied")

    before = packet()
    if when == "before":
        mark_applied()
    run = Run(("Jane Doe", "Acme first."), during=mark_applied)
    out, runner = revise(env, "resume", "Shorter", FakeRunner([run]))
    assert out.status == "failed"
    assert out.message == "#1 is marked applied, so its documents stay as they are"
    assert len(runner.prompts) == (0 if when == "before" else 1)
    assert packet() == before
    assert env.row()["status"] == "applied"


def test_a_change_made_before_applying_can_still_be_undone(env):
    built(env)
    path = env.folder() / RESUME
    before = path.read_bytes()
    assert revise(env, "resume", "Shorter")[0].status == "revised"
    with JobDB(env.db_path, create=False) as db, db.write():
        db.set_fields(1, status="applied")
    out = apply.undo(env.row(), "resume", applications=env.apps)
    assert out.status == "undone", out.message
    assert path.read_bytes() == before


def test_revising_the_essay_answers_recounts_their_lengths(env):
    env.posting = Posting(POSTING, [*RESUME_FORM, ESSAY], "describe")
    out, _ = env.build(FakeRunner([Run(), Run(answers=answers(WHY))]), essays=True)
    assert out.status == "built", out.message
    path = env.folder() / "answers.md"

    def shorten():
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace(WHY, "Acme ships agents."), encoding="utf-8")

    out, runner = revise(env, "answers", "Shorter", FakeRunner([Run(save=False, during=shorten)]))
    assert out.status == "revised", out.message
    text = path.read_text(encoding="utf-8")
    assert "Acme ships agents." in text and "Length: 3 of 200 words" in text
    assert "Save the result as exactly `answers.md`" in runner.prompts[0]


def rewrite_answers(env, path, *changes):
    """Revise the answers, the agent making each (old, new) change in answers.md: what the
    revision flagged, which notes.md lists too."""

    def edit():
        text = path.read_text(encoding="utf-8")
        for old, new in changes:
            assert old in text
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")

    out, _ = revise(env, "answers", "Reword it", FakeRunner([Run(save=False, during=edit)]))
    assert out.status == "revised", out.message
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    revision = notes.rsplit("answers: Reword it\n", 1)[1]
    assert re.findall(r"^  - (.+)$", revision, re.M) == out.flags
    return out.flags


def test_a_clean_revision_of_the_answers_flags_no_blank(env):
    path = essays_built(env)
    flags = rewrite_answers(env, path, (WHY, "I want to build agents at Acme."))
    assert "fill each [placeholder]" in path.read_text(encoding="utf-8")  # answers.md's intro
    assert flags == []


def test_a_revision_flags_the_blanks_its_drafts_have(env):
    path = essays_built(env)
    flags = rewrite_answers(env, path, (WHY, "I led [team size] people."))
    assert flags == ["answers.md has blanks to fill: [team size]"]


def test_a_revised_answer_over_its_limit_is_flagged_as_a_build_flags_it(env):
    long = " ".join(["word"] * 250)
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    out, _ = env.build(FakeRunner([Run(), Run(answers=answers(long, STORY))]), essays=True)
    over = "answers.md question 1 runs over its limit: 250 of 200 words: 50 over"
    assert over in out.flags
    path = env.folder() / "answers.md"
    assert rewrite_answers(env, path, (long, WHY)) == ["answers.md has blanks to fill: [product]"]
    assert rewrite_answers(env, path, (WHY, long)) == [over]
    assert "Length: 250 of 200 words: 50 over\n" in path.read_text(encoding="utf-8")


def test_a_revision_flags_a_question_left_without_a_draft(env):
    path = essays_built(env)
    fenced = f"```text\n{STORY}\n```"
    flags = rewrite_answers(env, path, (WHY, "Agents."), (fenced, apply.NO_DRAFT))
    assert flags == ["answers.md has no draft for question 2: write it yourself"]


def test_revising_a_survey_packets_answers_uses_the_prompt_that_drafted_them(env):
    env.posting = Posting(POSTING, [*RESUME_FORM, ESSAY], "describe")
    store = survey(env)
    out, _ = env.build(FakeRunner([Run(), Run(answers=answers(WHY))]), survey=store, essays=True)
    assert out.status == "built", out.message
    path = env.folder() / "answers.md"

    def shorten():
        path.write_text(path.read_text(encoding="utf-8").replace(WHY, "Short."), encoding="utf-8")

    runs = FakeRunner([Run(save=False, during=shorten)])
    out, runner = revise(env, "answers", "Shorter", runs, survey=store)
    assert out.status == "revised", out.message
    assert runner.prompts[0].startswith(bundled_prompt("profile-cover-letter") + "\n\n")


def test_a_packet_without_that_piece_cant_be_revised(env):
    built(env, form=RESUME_FORM)
    out, runner = revise(env, "letter", "Warmer")
    assert out.status == "failed" and "has no cover letter" in out.message
    assert runner.prompts == []
    out, _ = revise(env, "photo", "Warmer")
    assert out.status == "failed" and "resume, letter, answers or references" in out.message


def test_a_job_without_a_packet_cant_be_revised(env):
    out, runner = revise(env, "resume", "Shorter")
    assert out.status == "failed" and "no packet" in out.message
    assert runner.prompts == []


# --- adding a piece the application form also asks for, from the review ---


def add(env, piece, details="", runner=None, progress=None, survey=None, person=""):
    runner = FakeRunner() if runner is None else runner
    with JobDB(env.db_path, create=False) as db:
        out = apply.add(
            db,
            db.get(1),
            piece,
            details,
            prefs=Prefs(),
            applications=env.apps,
            resume_dir=env.resume,
            prompts_dir=None,
            opts=apply.Options(AgentSpec("claude"), progress=progress),
            runner=runner,
            today=date(2026, 11, 21),
            survey=survey,
            person=person,
        )
    return out, runner


def test_a_cover_letter_the_form_also_asks_for_is_written_into_the_packet(env):
    built(env, form=RESUME_FORM)
    assert not (env.folder() / LETTER).exists()
    seen = FakeProgress(can_ask=False)
    runner = FakeRunner([Run(("Dear Dana Lee",))])
    out, runner = add(env, "letter", "Address it to Dana Lee", runner, progress=seen)
    assert (out.status, out.message, out.files) == ("added", "", [LETTER])
    folder = env.folder()
    assert apply.docx_text(folder / LETTER) == "Dear Dana Lee"
    assert "Write in letter mode" in runner.prompts[0]
    assert f"The resume being sent is `{RESUME}`" in runner.prompts[0]
    assert "Address it to Dana Lee" in runner.prompts[0]
    assert f"`{LETTER}` is already saved" not in runner.prompts[0]  # written new, not revised
    assert seen.steps == [(1, "Writing your cover letter")]
    assert not (folder / "resume").exists() and not (folder / ".work").exists()
    assert not (folder / ".lock").exists()
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    assert "## Revisions\n\n- 2026-11-21 added the cover letter: Address it to Dana Lee\n" in notes
    assert env.row()["status"] == "ready"
    assert apply.earlier_version(folder, "letter") is None  # nothing to undo back to


def test_an_added_letter_is_named_after_the_applicant_like_the_resume(env):
    built(env, form=RESUME_FORM, person="Jane Doe")
    out, runner = add(env, "letter", "", FakeRunner([Run(("Dear Dana Lee",))]), person="Jane Doe")
    assert (out.status, out.message, out.files) == ("added", "", ["Jane_Doe_Cover_Letter.docx"])
    assert "The resume being sent is `Jane_Doe_Resume.docx`" in runner.prompts[0]
    assert apply.docx_text(env.folder() / "Jane_Doe_Cover_Letter.docx") == "Dear Dana Lee"


def test_an_added_letter_can_ask_the_applicant_first(env):
    built(env, form=RESUME_FORM)
    first = Run(save=False, during=asks(env.folder(), "Who is the hiring manager?"))
    seen = FakeProgress(answers=[["Dana Lee"]])
    out, runner = add(env, "letter", "", FakeRunner([first, Run()]), progress=seen)
    assert out.status == "added", out.message
    assert seen.asked == [(1, "letter", ["Who is the hiring manager?"])]
    assert "Answer: Dana Lee" in runner.prompts[1]


def test_an_added_letter_is_kept_for_a_later_essays_only_run(env):
    built(env, form=RESUME_FORM)
    out, _ = add(env, "letter")
    assert out.status == "added", out.message
    record = json.loads((env.folder() / ".checked.json").read_text(encoding="utf-8"))
    assert [d["kind"] for d in record["documents"]] == ["resume", "letter"]


def test_essays_the_form_also_asks_are_drafted_into_answers_md(env):
    built(env, form=RESUME_FORM)
    pasted = (
        "Why do you want to work at Acme?\nIn 200 words or fewer.\n\n"
        "Tell us about a time you changed your mind.\nMax 60 chars."
    )
    runner = FakeRunner([Run(answers=answers(WHY, STORY))])
    seen = FakeProgress(can_ask=False)
    out, runner = add(env, "answers", pasted, runner, progress=seen)
    assert (out.status, out.message, out.files) == ("added", "", ["answers.md"])
    assert out.drafted == 2
    prompt = runner.prompts[0]
    assert "Write in questions mode" in prompt
    assert "1. Why do you want to work at Acme?\n   In 200 words or fewer." in prompt
    assert f"The resume being sent is `{RESUME}`" in prompt
    assert seen.steps == [(1, "Drafting your essay answers")]
    text = (env.folder() / "answers.md").read_text(encoding="utf-8")
    assert "## 1. Why do you want to work at Acme?" in text
    assert "Help text: In 200 words or fewer." in text and "Length: 8 of 200 words" in text
    assert "Length: 59 of 60 characters" in text
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "- 2026-11-21 added the essay answers: 2 questions\n" in notes
    assert "  - answers.md has blanks to fill: [product]\n" in notes


def test_adding_essays_needs_the_questions(env):
    built(env, form=RESUME_FORM)
    out, runner = add(env, "answers", " \n ")
    assert out.status == "failed" and "paste the essay questions" in out.message
    assert runner.prompts == []


def test_essays_are_added_under_a_rule_on_using_ai(env):
    built(env, form=RESUME_FORM)
    with JobDB(env.db_path, create=False) as db:
        db.set_ai_rule(1, BAN)
    out, runner = add(env, "answers", "Why Acme?")
    assert out.status == "added" and len(runner.prompts) == 1


def test_a_piece_the_packet_has_is_revised_not_added(env):
    built(env)
    out, runner = add(env, "letter")
    assert out.status == "failed" and "already has a cover letter" in out.message
    assert runner.prompts == []
    out, _ = add(env, "photo")
    assert out.status == "failed" and "resume, letter, answers or references" in out.message


def test_a_failed_add_leaves_the_packet_as_it_was(env):
    built(env, form=RESUME_FORM)
    before = tree(env.folder())
    out, _ = add(env, "letter", "", FakeRunner([Run(broken=True)]))
    assert out.status == "failed" and "isn't a readable Word file" in out.message
    assert tree(env.folder()) == before
    out, _ = add(env, "answers", "Why Acme?", FakeRunner([Run(answers="not json")]))
    assert out.status == "failed" and "aren't readable" in out.message
    assert tree(env.folder()) == before


def test_a_job_without_a_packet_has_nothing_to_add_to(env):
    out, runner = add(env, "letter")
    assert out.status == "failed" and "no packet" in out.message
    assert runner.prompts == []


# --- undoing a revision from the review ---


def undo(env, piece):
    with JobDB(env.db_path, create=False) as db:
        row = db.get(1)
    return apply.undo(row, piece, applications=env.apps, today=date(2026, 11, 22))


def resume_text(env):
    return apply.docx_text(env.folder() / RESUME)


def test_a_revision_keeps_the_version_it_replaced_outside_the_packet(env):
    built(env)
    first = (env.folder() / RESUME).read_bytes()
    assert apply.earlier_version(env.folder(), "resume") is None
    out, _ = revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    assert out.status == "revised", out.message
    kept = env.folder() / "old-revisions" / f"1-{RESUME}"
    assert kept.read_bytes() == first
    assert apply.earlier_version(env.folder(), "resume") == kept
    assert apply.earlier_version(env.folder(), "letter") is None


def test_undo_puts_the_last_version_back_and_notes_it(env):
    built(env)
    first = (env.folder() / RESUME).read_bytes()
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    out = undo(env, "resume")
    assert (out.status, out.message, out.packet) == ("undone", "", "1_Acme_MLEngineer")
    assert out.files == [RESUME]
    assert (env.folder() / RESUME).read_bytes() == first
    assert apply.earlier_version(env.folder(), "resume") is None
    assert not (env.folder() / ".lock").exists()
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert notes.endswith(
        "## Revisions\n\n- 2026-11-21 resume: Shorter\n- 2026-11-22 resume: undid the last change\n"
    )


def test_revise_undo_and_revise_again_walks_back_one_change_at_a_time(env):
    built(env)
    for text in ("Second.", "Third."):
        out, _ = revise(env, "resume", text, FakeRunner([Run(("Jane Doe", text))]))
        assert out.status == "revised", out.message
    assert undo(env, "resume").status == "undone"
    assert resume_text(env) == "Jane Doe\nSecond."
    out, _ = revise(env, "resume", "Fourth.", FakeRunner([Run(("Jane Doe", "Fourth."))]))
    assert out.status == "revised", out.message
    assert undo(env, "resume").status == "undone"
    assert resume_text(env) == "Jane Doe\nSecond."
    assert undo(env, "resume").status == "undone"
    assert resume_text(env).startswith("Jane Doe") and "Second." not in resume_text(env)
    out = undo(env, "resume")
    assert out.status == "failed" and "no earlier resume" in out.message


def test_a_packet_keeps_only_the_latest_versions_of_each_piece(env, monkeypatch):
    monkeypatch.setattr(apply, "MAX_VERSIONS", 3)
    built(env)
    revise(env, "letter", "Warmer", FakeRunner([Run(("Dear Acme, warmly",))]))
    for n in range(1, 6):
        out, _ = revise(env, "resume", f"Edit {n}", FakeRunner([Run(("Jane Doe", f"Edit {n}."))]))
        assert out.status == "revised", out.message
    kept = sorted(p.name for p in (env.folder() / "old-revisions").iterdir())
    assert kept == [f"1-{LETTER}", f"4-{RESUME}", f"5-{RESUME}", f"6-{RESUME}"]
    for _ in range(3):
        assert undo(env, "resume").status == "undone"
    assert resume_text(env) == "Jane Doe\nEdit 2."
    out = undo(env, "resume")
    assert out.status == "failed" and "no earlier resume" in out.message
    assert undo(env, "letter").status == "undone"  # another piece's version is never pruned


def test_each_piece_undoes_only_its_own_changes(env):
    built(env)
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    revise(env, "letter", "Warmer", FakeRunner([Run(("Dear Acme, warmly",))]))
    assert undo(env, "letter").status == "undone"
    assert resume_text(env) == "Jane Doe\nShorter."
    assert apply.docx_text(env.folder() / LETTER) != "Dear Acme, warmly"
    assert apply.earlier_version(env.folder(), "letter") is None
    assert apply.earlier_version(env.folder(), "resume") is not None


def test_a_failed_revision_keeps_no_version_to_undo(env):
    built(env)
    out, _ = revise(env, "resume", "Shorter", FakeRunner([Run(broken=True)]))
    assert out.status == "failed"
    assert apply.earlier_version(env.folder(), "resume") is None
    assert not (env.folder() / "old-revisions").exists()


def test_undo_waits_for_a_run_working_on_the_packet(env):
    built(env)
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    (env.folder() / ".lock").touch()
    out = undo(env, "resume")
    assert out.status == "failed" and "another job-pipeline run" in out.message
    assert resume_text(env) == "Jane Doe\nShorter."


def test_undo_needs_a_packet_and_a_piece(env):
    out = undo(env, "resume")
    assert out.status == "failed" and "no packet" in out.message
    built(env)
    out = undo(env, "photo")
    assert out.status == "failed" and "resume, letter, answers or references" in out.message


# --- renaming an old packet's documents after the applicant, without a rebuild ---

NEW_RESUME = "Jane_Doe_Resume.docx"
NEW_LETTER = "Jane_Doe_Cover_Letter.docx"


def rename(env, person="Jane Doe"):
    return apply.rename_documents(env.row(), applications=env.apps, person=person)


def test_renaming_names_an_old_packets_documents_after_the_applicant(env):
    built(env)  # built before the applicant's name was known
    resume, letter = (env.folder() / RESUME).read_bytes(), (env.folder() / LETTER).read_bytes()
    out = rename(env)
    assert (out.status, out.message, out.packet) == ("renamed", "", "1_Acme_MLEngineer")
    assert out.files == [NEW_RESUME, NEW_LETTER]
    folder = env.folder()
    assert (folder / NEW_RESUME).read_bytes() == resume
    assert (folder / NEW_LETTER).read_bytes() == letter
    assert not (folder / RESUME).exists() and not (folder / LETTER).exists()
    assert apply.piece_file(folder, "resume") == NEW_RESUME
    assert not (folder / ".lock").exists()
    assert "1_Acme_MLEngineer_" not in (folder / "notes.md").read_text(encoding="utf-8")


def test_renaming_updates_the_checked_record_so_essays_only_still_reuses_them(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    env.build()
    assert rename(env).status == "renamed"
    out, runner = env.build(
        FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True, person="Jane Doe"
    )
    assert out.status == "built", out.message
    assert out.files[0] == NEW_RESUME
    assert f"The resume being sent is `{NEW_RESUME}`" in runner.prompts[0]


def test_renaming_takes_the_kept_versions_along_so_undo_still_works(env):
    built(env)
    first = (env.folder() / RESUME).read_bytes()
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    assert rename(env).status == "renamed"
    folder = env.folder()
    assert (folder / "old-revisions" / f"1-{NEW_RESUME}").read_bytes() == first
    out = undo(env, "resume")
    assert (out.status, out.files) == ("undone", [NEW_RESUME])
    assert (folder / NEW_RESUME).read_bytes() == first


def test_a_packet_already_named_after_the_applicant_is_left_as_it_is(env):
    built(env, person="Jane Doe")
    before = tree(env.folder())
    out = rename(env)
    assert (out.status, out.files) == ("unchanged", [])
    assert tree(env.folder()) == before


def test_renaming_needs_a_packet_and_an_applicant_name(env):
    out = rename(env)
    assert out.status == "failed" and "no packet" in out.message
    built(env)
    before = tree(env.folder())
    out = rename(env, person=" ?! ")
    assert out.status == "failed" and "name" in out.message
    assert tree(env.folder()) == before


def test_a_document_open_in_word_leaves_the_packet_as_it_was(env):
    built(env)
    (env.folder() / f"~${LETTER[2:]}").write_text("Word lock", encoding="utf-8")
    before = tree(env.folder())
    out = rename(env)
    assert out.status == "failed"
    assert LETTER in out.message and "open in Word" in out.message
    assert tree(env.folder()) == before


def test_a_name_already_taken_leaves_the_packet_as_it_was(env):
    built(env)
    write_docx(env.folder() / NEW_LETTER, ["Someone else's letter"])
    before = tree(env.folder())
    out = rename(env)
    assert out.status == "failed"
    assert NEW_LETTER in out.message and "already" in out.message
    assert tree(env.folder()) == before


def test_a_kept_versions_name_already_taken_leaves_the_packet_as_it_was(env):
    built(env)
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    write_docx(env.folder() / "old-revisions" / f"1-{NEW_RESUME}", ["Another"])
    before = tree(env.folder())
    out = rename(env)
    assert out.status == "failed" and f"1-{NEW_RESUME}" in out.message
    assert tree(env.folder()) == before


def test_a_rename_that_fails_partway_puts_back_what_it_moved(env, monkeypatch):
    built(env)
    before = tree(env.folder())
    real = os.replace

    def fail_on_the_letter(src, dst):
        if Path(src).name == LETTER:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(apply.os, "replace", fail_on_the_letter)
    out = rename(env)
    assert out.status == "failed"
    assert LETTER in out.message and "open in Word" in out.message
    assert tree(env.folder()) == before


def test_renaming_waits_for_a_run_working_on_the_packet(env):
    built(env)
    (env.folder() / ".lock").touch()
    out = rename(env)
    assert out.status == "skipped" and "another job-pipeline run" in out.message
    assert (env.folder() / RESUME).is_file()


# --- removing a piece added from the review, and adding more essay questions ---


def remove(env, piece):
    with JobDB(env.db_path, create=False) as db:
        row = db.get(1)
    return apply.remove(row, piece, applications=env.apps, today=date(2026, 11, 22))


def test_a_piece_added_from_the_review_can_be_removed_and_the_removal_is_noted(env):
    built(env, form=RESUME_FORM)
    folder = env.folder()
    assert not apply.was_added(folder, "letter")
    add(env, "letter", "To Dana Lee", FakeRunner([Run(("Dear Dana Lee",))]))
    assert apply.was_added(folder, "letter")
    assert not apply.was_added(folder, "resume")  # the build wrote it
    out = remove(env, "letter")
    assert (out.status, out.message, out.files) == ("removed", "", [LETTER])
    assert not (folder / LETTER).exists() and not (folder / ".lock").exists()
    assert not apply.was_added(folder, "letter")
    notes = (folder / "notes.md").read_text(encoding="utf-8")
    assert notes.endswith(
        "- 2026-11-21 added the cover letter: To Dana Lee\n- 2026-11-22 removed the cover letter\n"
    )
    record = json.loads((folder / ".checked.json").read_text(encoding="utf-8"))
    assert [d["kind"] for d in record["documents"]] == ["resume"]  # never reused by --essays-only


def test_only_a_piece_added_from_the_review_can_be_removed(env):
    built(env)
    before = tree(env.folder())
    out = remove(env, "letter")
    assert out.status == "failed" and "only remove a piece you added" in out.message
    out = remove(env, "resume")
    assert out.status == "failed" and "only remove a piece you added" in out.message
    assert tree(env.folder()) == before


def test_removing_an_added_piece_takes_its_revisions_with_it(env):
    built(env, form=RESUME_FORM)
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    add(env, "letter", "", FakeRunner([Run(("Dear Acme",))]))
    revise(env, "letter", "Warmer", FakeRunner([Run(("Dear Acme, warmly",))]))
    assert apply.earlier_version(env.folder(), "letter") is not None
    assert remove(env, "letter").status == "removed"
    assert apply.earlier_version(env.folder(), "letter") is None
    assert apply.earlier_version(env.folder(), "resume") is not None  # the resume's stay


def test_a_removed_piece_can_be_added_and_removed_again(env):
    built(env, form=RESUME_FORM)
    add(env, "letter", "", FakeRunner([Run(("Dear Acme",))]))
    assert remove(env, "letter").status == "removed"
    out = remove(env, "letter")
    assert out.status == "failed" and "no cover letter" in out.message
    out, _ = add(env, "letter", "", FakeRunner([Run(("Dear Acme, again",))]))
    assert out.status == "added", out.message
    assert apply.was_added(env.folder(), "letter")
    assert remove(env, "letter").status == "removed"


def test_a_rebuild_forgets_what_was_added(env):
    built(env, form=RESUME_FORM)
    add(env, "letter", "", FakeRunner([Run(("Dear Acme",))]))
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    out, _ = env.build(rebuild=True)
    assert out.status == "built", out.message
    assert not apply.was_added(env.folder(), "letter")  # this build wrote its letter


def leave_out(env, piece):
    """The review's builder generating the packet again without piece, which it keeps for undo."""
    folder = env.folder()
    with apply.replacing(folder, [file := apply.piece_file(folder, piece)]):
        (folder / file).unlink()


def checked_letter(env):
    record = json.loads((env.folder() / ".checked.json").read_text(encoding="utf-8"))
    return [d for d in record["documents"] if d["kind"] == "letter"]


def test_removing_an_added_letter_keeps_the_built_one_it_took_the_place_of(env):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    env.build(FakeRunner([Run(), Run(("Built letter",)), Run(answers=answers(WHY))]), essays=True)
    folder, record = env.folder(), checked_letter(env)
    leave_out(env, "letter")
    add(env, "letter", "", FakeRunner([Run(("Added letter",), reply="Added.")]))
    revise(env, "letter", "Warmer", FakeRunner([Run(("Added letter, warmer",))]))
    leave_out(env, "answers")
    add(env, "answers", "Why now?", FakeRunner([Run(answers=answers("Now."))]))
    assert checked_letter(env) != record

    assert remove(env, "letter").status == "removed"
    assert not (folder / LETTER).exists() and not apply.was_added(folder, "letter")
    kept = apply.earlier_version(folder, "letter")
    assert apply.docx_text(kept) == "Built letter"  # and not the added one's versions
    assert undo(env, "letter").status == "undone"
    assert apply.docx_text(folder / LETTER) == "Built letter"
    assert checked_letter(env) == record and not apply.was_added(folder, "letter")

    assert remove(env, "answers").status == "removed"
    assert undo(env, "answers").status == "undone"
    assert WHY in (folder / "answers.md").read_text(encoding="utf-8")
    assert "added" not in json.loads((folder / ".checked.json").read_text(encoding="utf-8"))
    out, _ = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert (out.status, out.files) == ("built", [RESUME, LETTER]), out.message


def test_undoing_back_past_an_add_leaves_the_built_letter_which_cant_be_removed(env):
    built(env)
    folder, record = env.folder(), checked_letter(env)
    before = apply.docx_text(folder / LETTER)
    leave_out(env, "letter")
    add(env, "letter", "", FakeRunner([Run(("Added letter",), reply="Added.")]))
    revise(env, "letter", "Warmer", FakeRunner([Run(("Added letter, warmer",))]))
    assert undo(env, "letter").status == "undone"
    assert apply.docx_text(folder / LETTER) == "Added letter" and apply.was_added(folder, "letter")
    assert undo(env, "letter").status == "undone"
    assert apply.docx_text(folder / LETTER) == before
    assert checked_letter(env) == record and not apply.was_added(folder, "letter")
    assert remove(env, "letter").status == "failed" and (folder / LETTER).is_file()


def test_a_renamed_packet_still_keeps_the_built_letter_under_an_added_one(env):
    built(env)
    leave_out(env, "letter")
    add(env, "letter", "", FakeRunner([Run(("Added letter",))]))
    assert rename(env).status == "renamed"
    assert remove(env, "letter").status == "removed"
    assert undo(env, "letter").status == "undone"
    file = apply.piece_file(env.folder(), "letter")
    assert file != LETTER and [d["file"] for d in checked_letter(env)] == [file]


def test_a_failed_add_over_a_built_letter_leaves_the_record_as_it_was(env):
    built(env)
    leave_out(env, "letter")
    before = tree(env.folder())
    out, _ = add(env, "letter", "", FakeRunner([Run(broken=True)]))
    assert out.status == "failed" and tree(env.folder()) == before


def test_an_essays_only_rebuild_keeps_a_letter_the_form_has_no_field_for(env):
    essays_built(env)
    folder = env.folder()
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    add(env, "letter", "To Dana Lee", FakeRunner([Run(("Dear [name]",))]))
    add(env, "answers", "Why now?", FakeRunner([Run(answers=answers("Now."))]))
    revise(env, "letter", "Warmer", FakeRunner([Run(("Dear Dana Lee",))]))
    for _ in range(2):  # a second one keeps them too
        out, _ = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
        assert (out.status, out.files) == ("built", [RESUME, LETTER]), out.message
        notes = (folder / "notes.md").read_text(encoding="utf-8")
        assert f"- Upload: {RESUME}, {LETTER}\n" in notes
        assert "- Cover letter: written (added from the review)\n" in notes
        assert notes.endswith(  # the last answers' lines go, as those answers do
            "\n## Revisions\n\n- 2026-11-21 resume: Shorter\n"
            "- 2026-11-21 added the cover letter: To Dana Lee\n"
            f"  - {LETTER} has blanks to fill: [name]\n"
            "- 2026-11-21 letter: Warmer\n"
        )
        assert apply.was_added(folder, "letter")
        assert not apply.was_added(folder, "answers")  # this build wrote them
    assert undo(env, "letter").status == "undone"
    assert apply.docx_text(folder / LETTER) == "Dear [name]"
    assert remove(env, "letter").status == "removed"
    out, _ = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert (out.status, out.files) == ("built", [RESUME])  # removed: not asked for again
    assert "- Cover letter: not needed\n" in (folder / "notes.md").read_text(encoding="utf-8")


def test_remove_waits_for_a_run_working_on_the_packet(env):
    built(env, form=RESUME_FORM)
    add(env, "letter", "", FakeRunner([Run(("Dear Acme",))]))
    (env.folder() / ".lock").touch()
    out = remove(env, "letter")
    assert out.status == "failed" and "another job-pipeline run" in out.message
    assert (env.folder() / LETTER).is_file()


def test_remove_needs_a_packet_and_a_piece(env):
    out = remove(env, "letter")
    assert out.status == "failed" and "no packet" in out.message
    built(env)
    out = remove(env, "photo")
    assert out.status == "failed" and "resume, letter, answers or references" in out.message


# --- a packet's documents renamed just before a review run claims its lock ---

NAMED_RESUME, NAMED_LETTER = "Jane_Doe_Resume.docx", "Jane_Doe_Cover_Letter.docx"


def before_the_claim(monkeypatch, change):
    """apply._claim faked: change(folder) runs just before the packet's .lock is claimed, as
    another run that finished in the moment between a review run's start and its claim."""
    claim = apply._claim

    def changed_first(lock):
        change(lock.parent)
        return claim(lock)

    monkeypatch.setattr(apply, "_claim", changed_first)


def renamed(old, new):
    """A change that renames document old to new, with the versions its revisions kept, as
    rename_documents does."""

    def rename(folder):
        (folder / old).rename(folder / new)
        kept = folder / "old-revisions"
        for path in sorted(kept.glob(f"*-{old}")) if kept.is_dir() else []:
            path.rename(kept / path.name.replace(old, new))

    return rename


def test_a_revision_works_on_the_document_renamed_before_its_claim(env, monkeypatch):
    built(env)
    before_the_claim(monkeypatch, renamed(RESUME, NAMED_RESUME))
    out, _ = revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    assert (out.status, out.message, out.files) == ("revised", "", [NAMED_RESUME])
    assert apply.docx_text(env.folder() / NAMED_RESUME) == "Jane Doe\nShorter."
    assert not (env.folder() / RESUME).exists()
    assert (env.folder() / "old-revisions" / f"1-{NAMED_RESUME}").is_file()


def test_an_undo_puts_back_the_document_renamed_before_its_claim(env, monkeypatch):
    built(env)
    first = (env.folder() / RESUME).read_bytes()
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    before_the_claim(monkeypatch, renamed(RESUME, NAMED_RESUME))
    out = undo(env, "resume")
    assert (out.status, out.message, out.files) == ("undone", "", [NAMED_RESUME])
    assert (env.folder() / NAMED_RESUME).read_bytes() == first
    assert not (env.folder() / RESUME).exists()  # never a second resume under the old name


def test_a_removal_deletes_the_document_renamed_before_its_claim(env, monkeypatch):
    built(env, form=RESUME_FORM)
    add(env, "letter", "", FakeRunner([Run(("Dear Acme",))]))
    before_the_claim(monkeypatch, renamed(LETTER, NAMED_LETTER))
    out = remove(env, "letter")
    assert (out.status, out.message, out.files) == ("removed", "", [NAMED_LETTER])
    assert not (env.folder() / NAMED_LETTER).exists()


def test_an_add_sees_the_document_another_run_wrote_before_its_claim(env, monkeypatch):
    built(env, form=RESUME_FORM)
    written = env.folder() / NAMED_LETTER

    def write_letter(folder):
        written.write_bytes((folder / RESUME).read_bytes())

    before_the_claim(monkeypatch, write_letter)
    out, runner = add(env, "letter", "", FakeRunner([Run(("Dear Acme",))]))
    assert out.status == "failed" and "already has a cover letter" in out.message
    assert runner.prompts == []
    assert not (env.folder() / LETTER).exists()  # never a second letter beside it
    assert not (env.folder() / ".lock").exists()


def essays_built(env):
    """A packet built with ESSAY_FORM's two essays drafted into answers.md."""
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    out, _ = env.build(FakeRunner([Run(), Run(answers=answers(WHY, STORY))]), essays=True)
    assert out.status == "built", out.message
    return env.folder() / "answers.md"


def test_more_essay_questions_are_drafted_after_the_answers_already_there(env):
    path = essays_built(env)
    before = path.read_text(encoding="utf-8")

    def meddle():  # the agent rewrites answers.md: the drafts already there must stay
        path.write_text("# Something else\n", encoding="utf-8")

    pasted = "What would you build first?\nIn 50 words or fewer.\n\nWhy now?"
    runner = FakeRunner([Run(answers=answers("A ranker for [team].", ""), during=meddle)])
    out, runner = add(env, "answers", pasted, runner)
    assert (out.status, out.message, out.files, out.drafted) == ("added", "", ["answers.md"], 1)
    assert "1. What would you build first?\n   In 50 words or fewer." in runner.prompts[0]
    text = path.read_text(encoding="utf-8")
    assert text.startswith(before)
    assert text[len(before) :] == (
        "\n## 3. What would you build first?\n\nHelp text: In 50 words or fewer.\n\n"
        "```text\nA ranker for [team].\n```\n\nLength: 4 of 50 words\n\n"
        "## 4. Why now?\n\n(no draft: write this one yourself)\n"
    )
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert "- 2026-11-21 added 2 more questions to the essay answers\n" in notes
    assert "  - answers.md has blanks to fill: [team]\n" in notes
    assert not apply.was_added(env.folder(), "answers")  # the build wrote answers.md
    assert undo(env, "answers").status == "undone"  # Undo last change takes them back
    assert path.read_text(encoding="utf-8") == before


def test_more_essay_questions_are_told_which_ones_are_already_answered(env):
    path = essays_built(env)
    asked = apply.answered_questions(path.read_text(encoding="utf-8"))
    assert len(asked) == 2
    out, runner = add(env, "answers", "Why now?", FakeRunner([Run(answers=answers("Now."))]))
    assert out.status == "added", out.message
    listed, _, done = runner.prompts[0].partition("### Questions already answered")
    assert "1. Why now?" in listed
    assert "`answers.md`" in done and "don't repeat a story" in done
    assert all(f"- {q}\n" in done and q not in listed for q in asked)


def test_a_numbered_heading_inside_a_draft_does_not_number_the_next_question(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    draft = "My year:\n## 2025. Shipped agents\nIt went well."
    out, _ = env.build(FakeRunner([Run(), Run(answers=answers(draft, STORY))]), essays=True)
    assert out.status == "built", out.message
    path = env.folder() / "answers.md"
    before = path.read_text(encoding="utf-8")
    out, _ = add(env, "answers", "Why now?", FakeRunner([Run(answers=answers("Now."))]))
    assert out.status == "added", out.message
    assert path.read_text(encoding="utf-8")[len(before) :].startswith("\n## 3. Why now?\n")
    assert undo(env, "answers").status == "undone"
    assert path.read_text(encoding="utf-8") == before


def test_a_first_draft_of_the_essays_lists_no_answered_questions(env):
    env.posting = Posting(POSTING, ESSAY_FORM, "describe")
    out, runner = env.build(FakeRunner([Run(), Run(answers=answers(WHY, STORY))]), essays=True)
    assert out.status == "built", out.message
    assert "already answered" not in runner.prompts[1]
    (env.folder() / "answers.md").unlink()
    out, runner = add(env, "answers", "Why now?", FakeRunner([Run(answers=answers("Now."))]))
    assert out.status == "added", out.message
    assert "already answered" not in runner.prompts[0]


def test_a_failed_run_for_more_questions_leaves_the_answers_as_they_were(env):
    path = essays_built(env)
    before = tree(env.folder())
    out, _ = add(env, "answers", "Why now?", FakeRunner([Run(answers="not json")]))
    assert out.status == "failed" and "aren't readable" in out.message
    assert tree(env.folder()) == before
    assert apply.earlier_version(env.folder(), "answers") is None
    assert path.is_file()


def test_more_questions_are_drafted_under_a_rule_on_using_ai(env):
    essays_built(env)
    with JobDB(env.db_path, create=False) as db:
        db.set_ai_rule(1, BAN)
    out, runner = add(env, "answers", "Why now?")
    assert out.status == "added" and len(runner.prompts) == 1


def test_a_rebuild_moves_the_kept_versions_aside_with_the_last_packet(env):
    built(env)
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    out, _ = env.build(FakeRunner([Run(("Rebuilt",))]), rebuild=True)
    assert out.status == "built", out.message
    folder = env.folder()
    assert apply.earlier_version(folder, "resume") is None
    assert (folder / "old-1" / "old-revisions" / f"1-{RESUME}").is_file()
    assert undo(env, "resume").status == "failed"
    assert resume_text(env) == "Rebuilt"


def test_a_failed_rebuild_puts_the_kept_versions_back(env):
    built(env)
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    out, _ = env.build(FakeRunner([Run(broken=True)]), rebuild=True)
    assert out.status == "failed"
    assert apply.earlier_version(env.folder(), "resume") is not None
    assert not (env.folder() / "old-1").exists()


def test_essays_only_moves_aside_only_the_answers_versions(env):
    env.posting = Posting(POSTING, LETTER_ESSAY_FORM, "describe")
    env.build(FakeRunner([Run(), Run(), Run(answers=answers("First draft."))]), essays=True)
    path = env.folder() / "answers.md"

    def shorten():
        path.write_text(path.read_text(encoding="utf-8") + "\nShorter.\n", encoding="utf-8")

    revise(env, "answers", "Shorter", FakeRunner([Run(save=False, during=shorten)]))
    revise(env, "resume", "Shorter", FakeRunner([Run(("Jane Doe", "Shorter."))]))
    assert apply.earlier_version(env.folder(), "answers") is not None
    out, _ = env.build(FakeRunner([Run(answers=answers(WHY, STORY))]), essays_only=True)
    assert out.status == "built", out.message
    folder = env.folder()
    assert apply.earlier_version(folder, "answers") is None
    assert apply.earlier_version(folder, "resume") is not None
    assert sorted(p.name for p in (folder / "old-1").iterdir()) == [
        "1-answers.md", "answers.md", "notes.md"
    ]  # fmt: skip


# ---------------------------------------------------------------- field conventions


def test_a_computer_scientists_cv_runs_multi_page_without_a_fitting_run(env, rendered):
    counts, _ = rendered
    counts.append(4)
    out, runner = env.build(prefs=Prefs(fields=("Research",)))
    assert out.status == "built", out.message
    assert len(runner.calls) == 1  # four pages, and nothing asks for them to be fitted
    assert not any("page" in f for f in out.flags)
    assert (
        "a CV, not a resume" in runner.prompts[0] and "### Field conventions" in runner.prompts[0]
    )
    assert "- One-page check: resume 4 pages (Fake)" in notes_of(env)


def test_an_artists_resume_is_fitted_to_two_pages_not_one(env, rendered):
    counts, _ = rendered
    counts += [3, 2]
    out, runner = env.build(prefs=Prefs(fields=("Creative, Arts & Media",)))
    assert out.status == "built", out.message
    assert len(runner.calls) == 2
    assert "runs to 3 pages. Edit it to fit on 2 pages" in runner.prompts[1]
    assert "Portfolio >" in runner.prompts[0]
    assert not any("page" in f for f in out.flags)  # two pages is within the limit
    assert "### Resume (second run to fit it)" in notes_of(env)


def test_an_artists_resume_still_over_two_pages_is_flagged(env, rendered):
    counts, _ = rendered
    counts += [4, 3]
    out, _ = env.build(prefs=Prefs(fields=("Creative, Arts & Media",)))
    assert f"{RESUME} runs to 3 pages even after a run to fit it: trim it to 2 pages" in " ".join(
        out.flags
    )


def test_an_electricians_resume_stays_one_page_with_licenses_first(env, rendered):
    counts, _ = rendered
    counts += [2, 1]
    out, runner = env.build(prefs=Prefs(fields=("Skilled Trades & Construction",)))
    assert out.status == "built", out.message
    assert len(runner.calls) == 2
    assert "Licenses >" in runner.prompts[0]
    assert "runs to 2 pages. Edit it to fit on one page" in runner.prompts[1]


def test_a_survey_build_follows_the_surveys_field_and_extras(env, rendered):
    counts, _ = rendered
    counts.append(3)
    store = survey(env)
    store.answer("fields", ["Research"])
    out, runner = env.build(survey=store)
    assert out.status == "built", out.message
    assert len(runner.calls) == 1 and "a CV, not a resume" in runner.prompts[0]


def test_a_build_with_no_field_keeps_its_run_note_as_it_was(env):
    out, runner = env.build()
    assert "### Field conventions" not in runner.prompts[0]


# --- pieces that aren't plain files ---


def swapped(env, make_link, name, target):
    """What an agent run does when it leaves a link to target where it was to save name."""

    def swap():
        path = env.folder() / name
        path.unlink(missing_ok=True)
        make_link(path, target)

    return swap


def test_a_build_refuses_a_link_the_run_left_as_its_document(env, make_link):
    outside = write_docx(env.tmp / "outside.docx", ["Someone else"])
    run = Run(save=False, during=swapped(env, make_link, RESUME, outside))
    out, _ = env.build(FakeRunner([run]))
    assert (out.status, out.message) == ("failed", f"the agent didn't save {RESUME}")


def test_a_build_refuses_a_document_a_later_run_made_a_link(env, make_link):
    outside = write_docx(env.tmp / "outside.docx", ["Someone else"])
    env.posting = Posting(POSTING, LETTER_FORM, "describe")
    runs = [Run(), Run(during=swapped(env, make_link, RESUME, outside))]
    out, _ = env.build(FakeRunner(runs))
    assert out.status == "failed" and RESUME in out.message


def test_a_document_saved_through_a_linked_folder_is_not_lifted(env, make_link):
    outside = write_docx(env.tmp / "elsewhere" / "x" / RESUME, ["Someone else"])

    def link():
        make_link(env.folder() / "applications", env.tmp / "elsewhere")

    out, _ = env.build(FakeRunner([Run(save=False, during=link)]))
    assert (out.status, out.message) == ("failed", f"the agent didn't save {RESUME}")
    assert outside.is_file()


def test_a_linked_piece_cant_be_revised_renamed_or_removed(env, make_link):
    built(env)
    outside = write_docx(env.tmp / "outside.docx", ["Someone else"])
    swapped(env, make_link, RESUME, outside)()
    before = outside.read_bytes()
    out, runner = revise(env, "resume", "Shorter")
    assert (out.status, out.message) == ("failed", "the packet has no resume to revise")
    assert not runner.calls
    assert remove(env, "resume").message == "the packet has no resume to remove"
    rename(env)
    assert (env.folder() / RESUME).is_symlink()
    assert outside.read_bytes() == before


def test_a_revision_that_leaves_a_link_is_undone(env, make_link):
    built(env)
    outside = env.tmp / "outside.docx"
    write_docx(outside, ["Someone else"])
    first = (env.folder() / RESUME).read_bytes()
    run = Run(save=False, during=swapped(env, make_link, RESUME, outside))
    out, _ = revise(env, "resume", "Shorter", FakeRunner([run]))
    assert out.status == "failed"
    path = env.folder() / RESUME
    assert not path.is_symlink() and path.read_bytes() == first


def test_adding_a_piece_replaces_a_link_in_its_place(env, make_link):
    built(env, form=RESUME_FORM)
    outside = write_docx(env.tmp / "outside.docx", ["Someone else"])
    before = outside.read_bytes()
    make_link(env.folder() / LETTER, outside)
    out, _ = add(env, "letter")
    assert out.status == "added", out.message
    assert apply.plain_file(env.folder() / LETTER)
    assert outside.read_bytes() == before


def test_notes_and_answers_are_never_written_through_a_link(env, make_link):
    built(env)
    outside = env.tmp / "outside.md"
    outside.write_text("Someone else's", encoding="utf-8")
    swapped(env, make_link, apply.NOTES, outside)()
    make_link(env.folder() / apply.ANSWERS, outside)
    out, _ = add(env, "answers", "Why Acme?", FakeRunner([Run(answers=answers("Because."))]))
    assert out.status == "added", out.message
    assert outside.read_text(encoding="utf-8") == "Someone else's"
    for name in (apply.NOTES, apply.ANSWERS):
        path = env.folder() / name
        assert apply.plain_file(path)
        assert "Someone else" not in path.read_text(encoding="utf-8")


def test_a_linked_posting_is_not_read_into_the_build(env, make_link):
    env.folder().mkdir(parents=True)
    outside = env.tmp / "outside.md"
    outside.write_text("Someone else's text. " * 40, encoding="utf-8")
    path = make_link(env.folder() / apply.DESCRIPTION, outside)
    before = outside.read_bytes()
    out, _ = env.build()
    assert out.status == "built", out.message
    assert apply.plain_file(path) and "Someone else" not in path.read_text(encoding="utf-8")
    assert outside.read_bytes() == before


# --- links in the resume sources ---


def link_folder(make_link, link, target):
    """A linked folder: on Windows a junction, which needs no privilege and is_symlink misses."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        make_link(link, target)


def copied(env, links):
    """The files in the packet's copy of the resume sources while the agent runs."""
    copy, seen = env.folder() / "resume", set()

    def look():
        seen.update(p.relative_to(copy).as_posix() for p in copy.rglob("*") if p.is_file())

    out, _ = env.build(FakeRunner([Run(during=look)]), resume_links=links)
    assert out.status == "built", out.message
    return seen


@pytest.fixture
def elsewhere(env):
    """A folder outside the resume sources, and a plain subfolder inside them."""
    folder = env.tmp / "elsewhere"
    folder.mkdir()
    (folder / "notes.md").write_text("Kept elsewhere.", encoding="utf-8")
    (env.resume / "older").mkdir()
    (env.resume / "older" / "2019.md").write_text("Ran the kiln.", encoding="utf-8")
    (env.resume / "older" / "~$2019.docx").write_text("Word lock", encoding="utf-8")
    return folder


PLAIN = {"profile.md", "template.docx", "older/2019.md"}


@pytest.mark.parametrize("links", [True, False])
def test_a_linked_folder_in_the_resume_sources_is_copied_only_when_links_are(
    env, make_link, elsewhere, links
):
    link_folder(make_link, env.resume / "linked", elsewhere)
    assert copied(env, links) == PLAIN | ({"linked/notes.md"} if links else set())


@pytest.mark.parametrize("links", [True, False])
def test_a_linked_file_in_the_resume_sources_is_copied_only_when_links_are(
    env, make_link, elsewhere, links
):
    make_link(env.resume / "linked.md", elsewhere / "notes.md")
    assert copied(env, links) == PLAIN | ({"linked.md"} if links else set())


def test_the_resume_folder_itself_may_be_a_link_when_links_in_it_are_left_out(
    env, make_link, elsewhere
):
    kept = env.resume.rename(env.tmp / "kept")
    link_folder(make_link, env.resume, kept)
    assert copied(env, links=False) == PLAIN


def test_a_missing_resume_folder_fails_the_build_when_links_are_left_out(env):
    env.resume.rename(env.tmp / "gone")
    out, _ = env.build(resume_links=False)
    assert out.status == "failed" and "couldn't copy the resume sources" in out.message


# --- a job applied to somewhere other than its posting's page (its apply link) ---

APPLY_LINK = "https://forms.example.com/apply/1"
LINK_FORM = [
    Field("CV", "file", True, "cv"),
    Field("Cover letter", "file", True, "cover"),
    Field("Why this program?", "long", True, "why"),
]


def link_job(env):
    with JobDB(env.db_path) as db:
        db.update(1, apply_url=APPLY_LINK)


def test_a_build_prepares_what_the_apply_links_form_asks_for(env):
    link_job(env)
    env.posting = Posting(POSTING, None, "describe")
    folder = saved_read(env, *LINK_FORM, url=APPLY_LINK, text="Form notes. " * 400)
    out, runner = env.build(essays=True, browser_forms=folder)  # no --agent-fill
    assert out.status == "built", out.message
    assert len(out.files) == 2  # the letter that form requires too
    assert "## 1. Why this program?" in (env.folder() / apply.ANSWERS).read_text(encoding="utf-8")
    notes = (env.folder() / "notes.md").read_text(encoding="utf-8")
    assert f"- Apply: {APPLY_LINK}" in notes and "form wasn't read" not in notes
    # the posting is still what it is tailored to, not the form's page
    assert POSTING in (env.folder() / "job_description.md").read_text(encoding="utf-8")
    row = env.row()
    assert (row["materials"], row["essays"], row["form_read"]) == ("Resume, Cover Letter", 1, True)


def test_a_build_without_a_read_of_the_apply_links_form_says_where_to_check(env, monkeypatch):
    from job_pipeline import agent_fill

    monkeypatch.setattr(agent_fill, "read_form", lambda *a, **kw: pytest.fail("not asked to"))
    link_job(env)
    env.posting = Posting(POSTING, None, "describe")
    out, _ = env.build(browser_forms=saved_read(env, *LINK_FORM))  # a read of the board's page
    assert out.status == "built" and len(out.files) == 1
    assert "application form not read: AI rule and essay questions not checked" in out.flags
    assert env.row()["form_read"] is False


def test_a_rule_on_the_apply_links_page_is_shown_and_the_packet_built(env, monkeypatch):
    from job_pipeline import agent_fill

    link_job(env)
    monkeypatch.setattr(agent_fill, "read_form", lambda *a, **kw: (LINK_FORM, BAN, None))
    env.posting = Posting(POSTING, None, "describe")
    out, _ = env.build(agent_fill=True)
    assert out.status == "built" and any(BAN in f for f in out.flags)
