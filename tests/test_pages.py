"""pages: render a .docx to PDF outside the agent and count its pages.

No test runs LibreOffice or Word: the exporters are fakes, and the two real ones are checked
through the command they would run, with subprocess.run replaced. The one exception opts in
(JOB_PIPELINE_REAL_WORD=1 on a Windows machine or Mac with Word) and opens the real Word once.
"""

import base64
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from pypdf import PdfWriter
from test_apply_build import write_docx

from job_pipeline import pages


def write_pdf(path: Path, count: int) -> Path:
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(612, 792)
    with path.open("wb") as f:
        writer.write(f)
    return path


def docx(tmp_path: Path) -> Path:
    path = tmp_path / "packet" / "1_Acme_Resume.docx"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"PK fake docx")
    return path


def fake(count: int, seen: list | None = None):
    def export(src: Path, out: Path) -> Path:
        if seen is not None:
            seen.append((src, src.read_bytes(), out))
        return write_pdf(out / "rendered.pdf", count)

    return export


def unavailable(src: Path, out: Path) -> Path:
    raise pages.Unavailable("not installed")


def failing(why: str):
    def export(src: Path, out: Path) -> Path:
        raise pages.ExportError(why)

    return export


def test_pdf_pages_counts_the_pages_of_a_pdf(tmp_path):
    assert pages.pdf_pages(write_pdf(tmp_path / "a.pdf", 1)) == 1
    assert pages.pdf_pages(write_pdf(tmp_path / "b.pdf", 3)) == 3


def test_pdf_space_measures_what_is_empty_above_the_bottom_margin(tmp_path):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    def space(*baselines: int) -> float | None:
        writer = PdfWriter()
        page = writer.add_blank_page(612, 792)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })  # fmt: skip
        fonts = DictionaryObject({NameObject("/F1"): font})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        lines = (f"BT /F1 12 Tf 1 0 0 1 72 {y} Tm (Line) Tj ET" for y in baselines)
        stream = DecodedStreamObject()
        stream.set_data("\n".join(lines).encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
        with (tmp_path / "a.pdf").open("wb") as f:
            writer.write(f)
        return pages.pdf_space(tmp_path / "a.pdf")

    assert space(708, 360) == pytest.approx(4)  # a 1 inch margin above, so 1 below
    assert space(744, 36) == pytest.approx(0)
    assert pages.pdf_lines(tmp_path / "a.pdf") == 2
    assert space(708, 360) and pages.pdf_space(tmp_path / "a.pdf", 0.5) == pytest.approx(4.5)
    assert space() is None and pages.pdf_lines(tmp_path / "a.pdf") is None
    (tmp_path / "bad.pdf").write_bytes(b"not a pdf")
    assert pages.pdf_space(tmp_path / "bad.pdf") is None


def test_an_unreadable_pdf_is_an_export_error(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    with pytest.raises(pages.ExportError, match="isn't a readable PDF"):
        pages.pdf_pages(bad)


def test_count_renders_a_copy_outside_the_packet_and_counts_its_pages(tmp_path):
    src, seen = docx(tmp_path), []
    rendered = pages.count(src, {"Fake": fake(2, seen)})
    assert (rendered.pages, rendered.by) == (2, "Fake")
    ((copy, data, out),) = seen
    assert data == b"PK fake docx" and copy.suffix == ".docx"
    assert src.parent not in (copy.parent, out, *copy.parents)  # never in the packet folder
    assert not copy.exists() and not out.exists()  # its temp folder is gone
    assert sorted(p.name for p in src.parent.iterdir()) == ["1_Acme_Resume.docx"]


def test_count_moves_past_an_exporter_that_is_not_installed(tmp_path):
    rendered = pages.count(docx(tmp_path), {"Missing": unavailable, "Next": fake(1)})
    assert (rendered.pages, rendered.by) == (1, "Next")


def test_count_moves_past_an_exporter_that_fails(tmp_path):
    rendered = pages.count(docx(tmp_path), {"Broken": failing("crashed"), "Next": fake(1)})
    assert (rendered.pages, rendered.by) == (1, "Next")


def test_count_with_no_exporter_installed_says_what_to_install(tmp_path):
    with pytest.raises(pages.Unavailable, match="LibreOffice"):
        pages.count(docx(tmp_path), {"Missing": unavailable})
    with pytest.raises(pages.Unavailable):
        pages.count(docx(tmp_path), {})


def test_count_when_every_exporter_fails_says_why_each_did(tmp_path):
    with pytest.raises(pages.ExportError) as e:
        pages.count(docx(tmp_path), {"A": failing("timed out"), "B": failing("crashed")})
    assert "A: timed out" in str(e.value) and "B: crashed" in str(e.value)


def test_an_exporter_that_writes_no_readable_pdf_fails(tmp_path):
    def junk(src, out):
        (out / "x.pdf").write_bytes(b"junk")
        return out / "x.pdf"

    with pytest.raises(pages.ExportError, match="isn't a readable PDF"):
        pages.count(docx(tmp_path), {"Junk": junk})


def test_render_keeps_the_pdf_it_rendered_where_it_is_asked_to(tmp_path):
    src, seen = docx(tmp_path), []
    keep = tmp_path / "cache" / "resume.pdf"
    keep.parent.mkdir()
    rendered = pages.render(src, keep, {"Missing": unavailable, "Fake": fake(2, seen)})
    assert (rendered.pages, rendered.by) == (2, "Fake")
    assert pages.pdf_pages(keep) == 2
    ((copy, _, out),) = seen
    assert not copy.exists() and not out.exists()  # rendered in a temp folder, then kept
    assert sorted(p.name for p in src.parent.iterdir()) == ["1_Acme_Resume.docx"]


def test_render_keeps_nothing_when_no_exporter_renders_it(tmp_path):
    keep = tmp_path / "resume.pdf"
    with pytest.raises(pages.Unavailable):
        pages.render(docx(tmp_path), keep, {})
    with pytest.raises(pages.ExportError):
        pages.render(docx(tmp_path), keep, {"Broken": failing("crashed")})
    assert not keep.exists()


def test_available_says_whether_any_exporter_is_installed(monkeypatch):
    assert pages.available({}) is False
    assert pages.available({"Fake": fake(1)}) is True  # an exporter with no check is installed
    monkeypatch.setattr(pages, "_soffice", lambda: None)
    monkeypatch.setattr(pages, "WINDOWS", False)
    monkeypatch.setattr(pages, "MACOS", False)
    real = {"LibreOffice": pages.libreoffice, "Word": pages.word}
    assert pages.available(real) is False
    monkeypatch.setattr(pages, "_soffice", lambda: "/usr/bin/soffice")
    assert pages.available(real) is True
    monkeypatch.setattr(pages, "_soffice", lambda: None)
    monkeypatch.setattr(pages, "WINDOWS", True)
    monkeypatch.setattr(pages.shutil, "which", lambda name: f"C:/Windows/{name}.exe")
    assert pages.available(real) is True


def test_available_uses_the_installed_exporters_by_default():
    assert pages.available() is False  # conftest's no_real_exporters leaves none


def test_the_real_exporters_are_libreoffice_then_word(monkeypatch):
    monkeypatch.undo()  # conftest's no_real_exporters
    assert pages.EXPORTERS == {"LibreOffice": pages.libreoffice, "Word": pages.word}


@pytest.fixture
def ran(monkeypatch):
    """subprocess.run in pages, faked: records each call and writes the PDF it would."""
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        if (kw.get("env") or {}).get("JOB_PIPELINE_PDF"):
            write_pdf(Path(kw["env"]["JOB_PIPELINE_PDF"]), 1)
        elif "--outdir" in argv:
            out, src = Path(argv[argv.index("--outdir") + 1]), Path(argv[-1])
            write_pdf(out / f"{src.stem}.pdf", 1)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(pages.subprocess, "run", run)
    return calls


def test_libreoffice_runs_headless_with_pinned_arguments_and_its_own_profile(
    tmp_path, monkeypatch, ran
):
    monkeypatch.setattr(pages, "_soffice", lambda: "/usr/bin/soffice")
    monkeypatch.setattr(pages, "_fc_match", lambda: None)  # the export is the only run
    src = tmp_path / "doc.docx"
    src.write_bytes(b"PK")
    out = tmp_path / "out"
    out.mkdir()
    pdf = pages.libreoffice(src, out)
    assert pdf == out / "doc.pdf" and pdf.is_file()
    ((argv, kw),) = ran
    profile = (out / "profile").as_uri()
    assert argv == [
        "/usr/bin/soffice", f"-env:UserInstallation={profile}", "--headless", "--norestore",
        "--convert-to", "pdf", "--outdir", str(out), str(src),
    ]  # fmt: skip
    assert kw["timeout"] == pages.EXPORT_WAIT


def test_libreoffice_not_installed_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_soffice", lambda: None)
    with pytest.raises(pages.Unavailable):
        pages.libreoffice(tmp_path / "doc.docx", tmp_path)


def test_libreoffice_that_times_out_or_fails_is_an_export_error(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "_soffice", lambda: "soffice")

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(pages.subprocess, "run", slow)
    with pytest.raises(pages.ExportError, match="didn't finish"):
        pages.libreoffice(tmp_path / "doc.docx", tmp_path)

    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "Error: source file could not be loaded")

    monkeypatch.setattr(pages.subprocess, "run", broken)
    with pytest.raises(pages.ExportError, match="could not be loaded"):
        pages.libreoffice(tmp_path / "doc.docx", tmp_path)


def test_libreoffice_failure_is_reported_by_its_last_stderr_line(tmp_path, monkeypatch):
    """LibreOffice's warnings come first and its error last, so only the last line is kept."""
    monkeypatch.setattr(pages, "_soffice", lambda: "soffice")
    stderr = (
        "Warning: failed to launch javaldx - java may not function correctly\n"
        "Error: source file could not be loaded\n"
    )

    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", stderr)

    monkeypatch.setattr(pages.subprocess, "run", broken)
    with pytest.raises(pages.ExportError) as caught:
        pages.libreoffice(tmp_path / "doc.docx", tmp_path)
    assert str(caught.value) == (
        "LibreOffice exited with code 1: Error: source file could not be loaded"
    )


def test_word_is_unavailable_off_windows_and_macos(tmp_path, monkeypatch):
    monkeypatch.setattr(pages, "WINDOWS", False)
    monkeypatch.setattr(pages, "MACOS", False)
    with pytest.raises(pages.Unavailable):
        pages.word(tmp_path / "doc.docx", tmp_path)


def test_word_exports_through_a_fixed_script_with_the_paths_in_the_environment(
    tmp_path, monkeypatch, ran
):
    monkeypatch.setattr(pages, "WINDOWS", True)
    monkeypatch.setattr(pages.shutil, "which", lambda name: f"C:/Windows/{name}.exe")
    src = tmp_path / "doc.docx"
    src.write_bytes(b"PK")
    pdf = pages.word(src, tmp_path)
    assert pdf.is_file()
    ((argv, kw),) = ran
    assert argv[:-1] == ["C:/Windows/powershell.exe", "-NoProfile", "-NonInteractive",
                         "-ExecutionPolicy", "Bypass", "-EncodedCommand"]  # fmt: skip
    script = base64.b64decode(argv[-1]).decode("utf-16-le")
    assert script == pages.WORD_SCRIPT  # the same script every time: no path in it
    assert "SaveAs2" in script and "AutomationSecurity = 3" in script
    assert kw["env"]["JOB_PIPELINE_DOCX"] == str(src)
    assert kw["env"]["JOB_PIPELINE_PDF"] == str(pdf)
    assert kw["timeout"] == pages.EXPORT_WAIT


@pytest.fixture
def word_run(tmp_path, monkeypatch):
    """Fake subprocess.run for pages.word: the first call is the PowerShell script, which
    writes `pid` to its pid file (if not None) and then does `outcome`; later calls are
    taskkill's. Returns every argv run."""
    monkeypatch.setattr(pages, "WINDOWS", True)
    monkeypatch.setattr(pages.shutil, "which", lambda name: f"C:/Windows/{name}.exe")
    calls: list[list[str]] = []

    def install(pid=None, outcome="timeout", taskkill=None):
        def run(argv, **kw):
            calls.append(argv)
            if len(calls) > 1:
                if taskkill:
                    raise taskkill
                return subprocess.CompletedProcess(argv, 0, "", "")
            if pid is not None:
                Path(kw["env"]["JOB_PIPELINE_PIDFILE"]).write_text(pid)
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
            return subprocess.CompletedProcess(argv, outcome, "", "boom")

        monkeypatch.setattr(pages.subprocess, "run", run)
        return calls

    return install


def test_word_script_records_the_pid_of_the_word_it_started(tmp_path, monkeypatch, ran):
    monkeypatch.setattr(pages, "WINDOWS", True)
    monkeypatch.setattr(pages.shutil, "which", lambda name: f"C:/Windows/{name}.exe")
    pages.word(tmp_path / "doc.docx", tmp_path)
    ((_, kw),) = ran
    assert Path(kw["env"]["JOB_PIPELINE_PIDFILE"]).parent == tmp_path
    assert "JOB_PIPELINE_PIDFILE" in pages.WORD_SCRIPT


def test_word_script_finds_its_pid_without_words_window_handle():
    """Hidden Word has no window handle, and casting its null Hwnd to an IntPtr failed every
    export with 'Cannot convert null to type "System.IntPtr"' (#249). The PID comes from the
    WINWORD processes that weren't running before, in a try of its own, so a failure to tell
    them apart never stops the export."""
    script = pages.WORD_SCRIPT
    assert "Hwnd" not in script and "IntPtr" not in script
    started = script.index("New-Object -ComObject Word.Application")
    lookup = script.index("Get-Process -Name WINWORD", started)
    guard = script.rindex("try {", started, lookup)  # a try opened after Word starts
    swallowed = script.index("} catch {}", lookup)
    assert started < guard < lookup < swallowed < script.index("Documents.Open")


def test_word_that_times_out_ends_the_word_it_started(tmp_path, word_run):
    calls = word_run(pid="4242")
    with pytest.raises(pages.ExportError, match="didn't finish"):
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert calls[1:] == [["taskkill", "/PID", "4242", "/F", "/FI", "IMAGENAME eq WINWORD.EXE"]]


def test_word_that_times_out_before_writing_a_pid_ends_nothing(tmp_path, word_run):
    calls = word_run(pid=None)
    with pytest.raises(pages.ExportError, match="didn't finish"):
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert len(calls) == 1


@pytest.mark.parametrize("pid", ["", "0", "-5", "not a pid"])
def test_word_timeout_with_an_unusable_pid_ends_nothing(tmp_path, word_run, pid):
    calls = word_run(pid=pid)
    with pytest.raises(pages.ExportError, match="didn't finish"):
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert len(calls) == 1


@pytest.mark.parametrize("failure", [OSError("no taskkill"), subprocess.TimeoutExpired("x", 30)])
def test_word_timeout_still_reports_when_taskkill_fails(tmp_path, word_run, failure):
    word_run(pid="4242", taskkill=failure)
    with pytest.raises(pages.ExportError, match="didn't finish"):
        pages.word(tmp_path / "doc.docx", tmp_path)


WORD_PATH = r"(C:\Users\me\AppData\Local\Temp\job-pipeline-pdf-x\document.docx)"


@pytest.mark.parametrize(
    "message, reported",
    [
        (  # a corrupt .docx: the reason, then suggestions, then the path
            "Word experienced an error trying to open the file.\r\n"
            "Try these suggestions.\r\n"
            "* Check the file permissions for the document or drive.\r\n"
            "* Make sure there is sufficient free memory and disk space.\r\n"
            "* Open the file with the Text Recovery converter.\r\n"
            f"{WORD_PATH}\r\n",
            "Word experienced an error trying to open the file. Try these suggestions."
            " * Check the file permissions for the document or drive."
            " * Make sure there is sufficient free memory and disk space."
            f" * Open the file with the Text Recovery converter. {WORD_PATH}",
        ),
        (  # a missing file: the reason, then the path
            "Sorry, we couldn't find your file. Was it moved, renamed, or deleted?\r\n"
            f"{WORD_PATH}\r\n",
            f"Sorry, we couldn't find your file. Was it moved, renamed, or deleted? {WORD_PATH}",
        ),
    ],
)
def test_word_failure_reports_its_whole_multi_line_message(
    tmp_path, monkeypatch, message, reported
):
    """Word's COM errors run over several lines and end with the file's path, so the last
    line alone told the person nothing (#277): every line is kept, joined by spaces."""
    monkeypatch.setattr(pages, "WINDOWS", True)
    monkeypatch.setattr(pages.shutil, "which", lambda name: f"C:/Windows/{name}.exe")

    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, message, "")

    monkeypatch.setattr(pages.subprocess, "run", broken)
    with pytest.raises(pages.ExportError) as caught:
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert str(caught.value) == f"Word exited with code 1: {reported}"


def test_word_failure_prefers_its_scripts_message_over_stderr(tmp_path, monkeypatch):
    """The script writes Word's error to stdout; anything PowerShell put on stderr (such as
    its serialized progress records) isn't the reason."""
    monkeypatch.setattr(pages, "WINDOWS", True)
    monkeypatch.setattr(pages.shutil, "which", lambda name: f"C:/Windows/{name}.exe")

    def broken(argv, **kw):
        return subprocess.CompletedProcess(
            argv, 1, "Word experienced an error trying to open the file.\r\n", "#< CLIXML\r\n"
        )

    monkeypatch.setattr(pages.subprocess, "run", broken)
    with pytest.raises(pages.ExportError) as caught:
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert str(caught.value) == (
        "Word exited with code 1: Word experienced an error trying to open the file."
    )


def test_word_failure_with_only_stderr_reports_stderr(tmp_path, word_run):
    word_run(outcome=1)  # the fake writes "boom" to stderr and nothing to stdout
    with pytest.raises(pages.ExportError) as caught:
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert str(caught.value) == "Word exited with code 1: boom"


def test_word_that_fails_without_timing_out_ends_nothing(tmp_path, word_run):
    calls = word_run(pid="4242", outcome=1)
    with pytest.raises(pages.ExportError, match="exited with code 1"):
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert len(calls) == 1


@pytest.fixture
def mac(tmp_path, monkeypatch):
    """A Mac with Word, faked: its app and home are in tmp_path, and subprocess.run does what
    mkdir, cp, rm and osascript would. `fail` maps a program to the exception it raises or the
    stderr it fails with. Returns (every (argv, kwargs) run, fail, Word's container)."""
    app, home = tmp_path / "Microsoft Word.app", tmp_path / "home"
    container = home / "Library" / "Containers" / "com.microsoft.Word" / "Data"
    app.mkdir()
    container.mkdir(parents=True)
    monkeypatch.setattr(pages, "WINDOWS", False)
    monkeypatch.setattr(pages, "MACOS", True)
    monkeypatch.setattr(pages, "_mac_word_places", lambda: [app])
    monkeypatch.setattr(pages.Path, "home", lambda: home)
    calls, fail = [], {}

    def run(argv, **kw):
        calls.append((argv, kw))
        program = argv[0].rsplit("/", 1)[-1]
        why = fail.get(program)
        if isinstance(why, Exception):
            raise why
        if why:
            return subprocess.CompletedProcess(argv, 1, "", why)
        if program == "mkdir":
            Path(argv[-1]).mkdir()
        elif program == "cp":
            shutil.copyfile(argv[-2], argv[-1])
        elif program == "osascript":
            assert Path(argv[-2]).read_bytes() == b"PK"  # Word is given a copy it can read
            write_pdf(Path(argv[-1]), 1)
        elif program == "rm":
            shutil.rmtree(argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(pages.subprocess, "run", run)
    return calls, fail, container


def mac_docx(tmp_path: Path) -> Path:
    src = tmp_path / "doc.docx"
    src.write_bytes(b"PK")
    return src


def test_word_on_a_mac_exports_through_a_fixed_script_in_words_own_folder(tmp_path, mac):
    calls, _, container = mac
    pdf = pages.word(mac_docx(tmp_path), tmp_path)
    assert pdf == tmp_path / "doc.pdf" and pages.pdf_pages(pdf) == 1
    assert [argv[0] for argv, _ in calls] == [
        "/bin/mkdir", "/bin/cp", "/usr/bin/osascript", "/bin/cp", "/bin/rm",
    ]  # fmt: skip
    argv, kw = calls[2]
    copy, made = Path(argv[-2]), Path(argv[-1])
    # The same script every time, with the paths as its arguments.
    assert argv == ["/usr/bin/osascript", "-e", pages.MAC_WORD_SCRIPT, str(copy), str(made)]
    assert copy.parent == made.parent and copy.parent.parent == container
    assert all(kw["timeout"] <= pages.EXPORT_WAIT for _, kw in calls)
    assert list(container.iterdir()) == []


def test_each_word_export_on_a_mac_has_a_document_name_of_its_own(tmp_path, mac):
    """The script closes its document by name, so no name may be one the person has open."""
    calls, _, _ = mac
    pages.word(mac_docx(tmp_path), tmp_path)
    pages.word(mac_docx(tmp_path), tmp_path)
    names = {Path(argv[-2]).name for argv, _ in calls if argv[0].endswith("osascript")}
    assert len(names) == 2 and all(n.startswith("job-pipeline-") for n in names)


def test_the_mac_word_script_opens_read_only_and_closes_only_its_own_document():
    script = pages.MAC_WORD_SCRIPT
    opened = script.index("open file name")
    assert "read only true" in script and "add to recent files false" in script
    assert script.index("to msoAutomationSecurityForceDisable") < opened
    assert "file format format PDF" in script
    assert "close document docName saving no" in script
    # The frontmost document may be the person's, and quitting would close all of theirs.
    assert "active document" not in script and "quit" not in script


@pytest.mark.parametrize(
    "why, reported",
    [
        (subprocess.TimeoutExpired("osascript", 120), "didn't finish"),  # nobody to answer
        ("execution error: Not authorized to send Apple events (-1743)", "Not authorized"),
    ],
)
def test_word_on_a_mac_that_is_not_allowed_or_hangs_is_an_export_error(
    tmp_path, mac, why, reported
):
    calls, fail, container = mac
    fail["osascript"] = why
    with pytest.raises(pages.ExportError, match=reported):
        pages.word(mac_docx(tmp_path), tmp_path)
    assert calls[-1][0][0] == "/bin/rm" and list(container.iterdir()) == []
    # Word may hold the person's documents, so nothing ends it.
    assert not any("kill" in argv[0] for argv, _ in calls)


def test_word_on_a_mac_whose_folder_cannot_be_used_is_an_export_error(tmp_path, mac):
    calls, fail, _ = mac
    fail["mkdir"] = "mkdir: Data: Operation not permitted"
    with pytest.raises(pages.ExportError, match="Operation not permitted"):
        pages.word(mac_docx(tmp_path), tmp_path)
    assert len(calls) == 1


def test_word_on_a_mac_still_returns_its_pdf_when_the_clean_up_fails(tmp_path, mac):
    _, fail, _ = mac
    fail["rm"] = subprocess.TimeoutExpired("rm", 30)
    assert pages.word(mac_docx(tmp_path), tmp_path).is_file()


def test_word_that_is_not_installed_on_a_mac_is_unavailable(tmp_path, mac, monkeypatch):
    calls, _, _ = mac
    assert pages.available({"Word": pages.word}) is True
    monkeypatch.setattr(pages, "_mac_word_places", lambda: [tmp_path / "none.app"])
    assert pages.available({"Word": pages.word}) is False
    with pytest.raises(pages.Unavailable):
        pages.word(tmp_path / "doc.docx", tmp_path)
    assert calls == []


@pytest.mark.skipif(
    not ((pages.WINDOWS or pages.MACOS) and os.environ.get("JOB_PIPELINE_REAL_WORD")),
    reason="opens the real Word: set JOB_PIPELINE_REAL_WORD=1 on Windows or a Mac with Word",
)
def test_real_word_counts_the_pages_of_a_docx(tmp_path):
    """The script as Word runs it, end to end (#249 was an error only a real Word showed)."""
    src = write_docx(tmp_path / "doc.docx", ["One short page."])
    assert pages.count(src, {"Word": pages.word}) == pages.Rendered(1, "Word")


def test_only_google_docs_bullets_change_font_for_libreoffice():
    def level(char: str, font: str) -> str:
        return f'<w:lvl w:ilvl="0"><w:lvlText w:val="{char}"/><w:rFonts w:ascii="{font}"/></w:lvl>'

    kept = level("•", "Noto Sans Symbols") + level("o", "Courier New")
    before = (level("●", "Noto Sans Symbols") + kept).encode()
    assert pages._bullets_as_in_word(before) == (level("●", "Times New Roman") + kept).encode()


@pytest.mark.parametrize(
    "drawn_in, unmatched",
    [("Resume Garamond", ()), ("Garamond,Garamond MT", ()), ("DejaVu Serif", ("Garamond",))],
)
def test_a_font_drawn_in_one_of_other_widths_is_unmatched(monkeypatch, drawn_in, unmatched):
    monkeypatch.setattr(pages.sys, "platform", "linux")
    monkeypatch.setattr(pages.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(pages.docx_page, "fonts", lambda docx: {"Garamond": 95, "Odd One": 5})
    asked = []

    def run(argv, **kwargs):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, drawn_in, "")

    monkeypatch.setattr(pages.subprocess, "run", run)
    assert pages.unmatched_fonts(Path("resume.docx")) == unmatched
    assert [argv[-1] for argv in asked] == [":family=Garamond"]  # not one with little text


def test_fonts_are_not_judged_where_fontconfig_cant_tell(monkeypatch):
    monkeypatch.setattr(pages.shutil, "which", lambda name: None)
    assert pages.unmatched_fonts(Path("resume.docx")) == ()


def test_words_own_bullets_take_symbols_height_only_where_its_stand_in_is():
    level = (
        '<w:lvl w:ilvl="0"><w:lvlText w:val="\uf0b7"/><w:rPr><w:rFonts w:ascii="Symbol" '
        'w:hAnsi="Symbol"/></w:rPr></w:lvl>'
    ).encode()
    assert pages._bullets_as_in_word(level) == level
    changed = pages._bullets_as_in_word(level, symbol=True).decode()
    assert 'w:val="•"' in changed and changed.count('"Resume Symbol"') == 2
