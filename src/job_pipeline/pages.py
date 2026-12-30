"""Render a packet's .docx to PDF and count its pages, for apply's one-page check and the
ui review's PDF previews (previews.py keeps those).

job-pipeline does this itself, after the agent's run, rather than leaving it to the agent: the
agent's shell then needs no PowerShell or LibreOffice (both run anything), and LibreOffice
can't start inside Claude Code's Linux sandbox anyway. Each exporter gets a copy of the file in
a temp folder of its own, never the packet folder, with every argument pinned here (Word for
Mac gets a second copy, in the one place its sandbox lets it work).

The file is the agent's work, so it is treated as untrusted: Word opens it read-only with
macros forced off, and LibreOffice runs headless on a throwaway profile (its default macro
security runs no unsigned macros). A .docx can't hold macros in the first place.
"""

from __future__ import annotations

import base64
import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from . import docx_page, margins, service_tokens

WINDOWS = os.name == "nt"
MACOS = sys.platform == "darwin"
EXPORT_WAIT = 120  # seconds: Word's export can hang when run unattended
COPY = "document.docx"

Exporter = Callable[[Path, Path], Path]  # (the .docx copy, a folder to write in) -> its PDF


class Unavailable(Exception):
    """No exporter is installed here: the check is skipped, not failed."""


class ExportError(Exception):
    """An exporter is installed but couldn't render the file."""


@dataclass(frozen=True)
class Rendered:
    pages: int
    by: str  # the exporter that rendered it
    # inches left empty below the last page's text, above its bottom margin (None: unknown)
    space: float | None = field(default=None, compare=False)
    # the printed lines on the last page (None: unknown)
    lines: int | None = field(default=None, compare=False)
    # fonts it is set in that were drawn in another of other widths, so the rest is a guess
    unmatched: tuple[str, ...] = field(default=(), compare=False)


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _last_line(done: subprocess.CompletedProcess) -> str:
    """LibreOffice's reason: its last stderr line (warnings come first), else stdout's."""
    return next((lines[-1] for lines in (_lines(done.stderr), _lines(done.stdout)) if lines), "")


def _word_message(done: subprocess.CompletedProcess) -> str:
    """Word's reason: the script writes Word's error to stdout, and Word's COM errors run
    over several lines that end with the file's path, so every line is kept, joined by
    spaces. stderr (PowerShell's own output) is the fallback."""
    return " ".join(_lines(done.stdout)) or " ".join(_lines(done.stderr))


def _run(
    argv: list[str],
    what: str,
    env: Mapping[str, str] | None = None,
    on_timeout: Callable[[], None] | None = None,
    reason: Callable[[subprocess.CompletedProcess], str] = _last_line,
) -> None:
    env = service_tokens.without(os.environ if env is None else env)
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, errors="replace", timeout=EXPORT_WAIT, env=env
        )
    except subprocess.TimeoutExpired:
        if on_timeout:
            on_timeout()
        raise ExportError(f"{what} didn't finish within {EXPORT_WAIT} s") from None
    except OSError as e:
        raise ExportError(f"{what} couldn't start: {e}") from None
    if done.returncode != 0:
        why = reason(done)
        raise ExportError(f"{what} exited with code {done.returncode}{why and ': ' + why}")


def _soffice() -> str | None:
    """LibreOffice's soffice: on PATH, else where its installer puts it on Windows and macOS."""
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    places = [Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")]
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        if base := os.environ.get(var):
            places.append(Path(base) / "LibreOffice" / "program" / "soffice.exe")
    return next((str(p) for p in places if p.is_file()), None)


# A Google Docs download sets its lists' bullets in Noto Sans Symbols, which has none of these
# characters. Word then draws them in Times New Roman, on a line of that font's height, while
# LibreOffice keeps the height of the font named, half as tall again: a page of bullets that is
# full in LibreOffice then ends an inch and a half early in Word.
_LEVEL = re.compile(rb"<w:lvl\b.*?</w:lvl>", re.DOTALL)
_BULLET = re.compile('w:lvlText w:val="(?:●|○|■|▪)"'.encode())
# Word's own bullet, in Symbol, makes its line that font's height in Word but not in LibreOffice:
# an inch or so over a page. The image has a font of that height with the bullet in it.
_WORD_BULLET = 'w:lvlText w:val="\uf0b7"'.encode()
_SYMBOL = "Resume Symbol"


def _bullets_as_in_word(numbering: bytes, symbol: bool = False) -> bytes:
    """numbering.xml with its bullets as Word draws them; Word's own ones only with symbol, where
    _SYMBOL is installed."""

    def level(m: re.Match[bytes]) -> bytes:
        if symbol and _WORD_BULLET in m[0]:
            return (
                m[0]
                .replace(_WORD_BULLET, 'w:lvlText w:val="•"'.encode())
                .replace(b'"Symbol"', f'"{_SYMBOL}"'.encode())
            )
        if not _BULLET.search(m[0]):
            return m[0]
        return m[0].replace(b'"Noto Sans Symbols"', b'"Times New Roman"')

    return _LEVEL.sub(level, numbering)


# Fonts whose letters are exactly as wide as another's, by the names fontconfig gives. The Resume
# ones are the image's own (deploy/fonts/build.py).
_AS_WIDE = {
    "arial": "liberation sans",
    "helvetica": "liberation sans",
    "times new roman": "liberation serif",
    "times": "liberation serif",
    "courier new": "liberation mono",
    "calibri": "carlito",
    "garamond": "resume garamond",
    "cambria": "resume cambria",
    "georgia": "resume georgia",
}
_MUCH = 0.1  # the share of a document's text a font must set for its widths to matter


def _fc_match() -> str | None:
    return shutil.which("fc-match") if sys.platform.startswith("linux") else None


def _has_symbol() -> bool:
    match = _fc_match()
    return match is not None and _has_font(match, _SYMBOL)


def unmatched_fonts(docx: Path) -> tuple[str, ...]:
    """The fonts much of docx is set in that LibreOffice draws here in another of other widths, so
    its lines break elsewhere than in Word. Told by fontconfig, so on Linux only: Windows and macOS
    have most of these fonts. Empty when it can't be told."""
    match = _fc_match()
    if not match:
        return ()
    try:
        used = docx_page.fonts(docx)
    except ValueError:
        return ()
    total = sum(used.values())
    return tuple(
        name for name, n in used.items() if n > total * _MUCH and not _has_font(match, name)
    )


def _has_font(match: str, name: str) -> bool:
    """Whether fontconfig finds name itself or a font as wide. True when it can't say."""
    try:
        done = subprocess.run(
            [match, "-f", "%{family}", f":family={name}"],
            capture_output=True, text=True, errors="replace", timeout=20,
            env=service_tokens.without(os.environ),
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return True
    found = {family.strip().lower() for family in done.stdout.split(",")} - {""}
    return (
        done.returncode != 0
        or not found
        or bool({name.lower(), _AS_WIDE.get(name.lower())} & found)
    )


def libreoffice(docx: Path, out: Path) -> Path:
    """Export with LibreOffice, docx (a copy, as every exporter gets) first changed to lay its
    bullets out as Word does, on a profile of its own in `out` (the person's own profile
    is never touched, and a second run never waits on its lock)."""
    exe = _soffice()
    if not exe:
        raise Unavailable("LibreOffice isn't installed")
    with contextlib.suppress(*docx_page.UNREADABLE):  # then it is rendered as it is
        symbol = _has_symbol()
        docx_page.rewrite(
            docx, "word/numbering.xml", lambda xml: _bullets_as_in_word(xml, symbol=symbol)
        )
    profile = (out / "profile").as_uri()
    _run([exe, f"-env:UserInstallation={profile}", "--headless", "--norestore",
          "--convert-to", "pdf", "--outdir", str(out), str(docx)], "LibreOffice")  # fmt: skip
    pdf = out / f"{docx.stem}.pdf"
    if not pdf.is_file():
        raise ExportError("LibreOffice wrote no PDF")
    return pdf


# Word through COM: hidden, no dialogs, macros forced off (msoAutomationSecurityForceDisable),
# the file opened read-only and saved as PDF (wdFormatPDF = 17), then Word quit without saving
# (the [ref] arguments are how PowerShell passes Close's and Quit's by-reference options). An
# error comes back as Word's message on stdout, which can run over several lines
# (_word_message keeps them all). The paths come from the environment, so the script never
# changes and no file name is ever parsed as PowerShell. The PID of the Word it started (the one
# WINWORD process that wasn't running before; Word's Hwnd is empty while hidden) goes to a file
# as soon as Word is up, so a timeout can end that Word and never one the person had open. Best
# effort: if it can't be told apart, nothing is recorded and the export carries on.
WORD_SCRIPT = """\
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {
    $open = @(Get-Process -Name WINWORD -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
    $word = New-Object -ComObject Word.Application
    try {
        try {
            $started = @(Get-Process -Name WINWORD -ErrorAction SilentlyContinue |
                ForEach-Object { $_.Id } | Where-Object { $open -notcontains $_ })
            if ($started.Count -eq 1) {
                [System.IO.File]::WriteAllText($env:JOB_PIPELINE_PIDFILE, [string]$started[0])
            }
        } catch {}
        $word.Visible = $false
        $word.DisplayAlerts = 0
        $word.AutomationSecurity = 3
        $doc = $word.Documents.Open($env:JOB_PIPELINE_DOCX, $false, $true, $false)
        try {
            $doc.SaveAs2($env:JOB_PIPELINE_PDF, 17)
        } finally {
            $doc.Close([ref]0)
            [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($doc)
        }
    } finally {
        $word.Quit([ref]0)
        [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($word)
    }
} catch {
    [Console]::Out.WriteLine($_.Exception.Message)
    exit 1
}
"""


def _end_word(pidfile: Path) -> None:
    """End the Word a timed-out export started, by the PID its script wrote. taskkill's filter
    ends only a process still named WINWORD.EXE, so a reused PID is safe."""
    try:
        wordpid = int(pidfile.read_text().strip())
    except (OSError, ValueError):
        return
    if wordpid <= 0:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(wordpid), "/F", "/FI", "IMAGENAME eq WINWORD.EXE"],
            capture_output=True, timeout=30,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        pass


def _word_shell() -> str | None:
    """The PowerShell Word's export runs in: on Windows only."""
    return (shutil.which("powershell") or shutil.which("pwsh")) if WINDOWS else None


# Word for Mac through AppleScript, in the terms of Word's own scripting dictionary (Word.sdef).
# The paths are osascript's arguments, so the script never changes. The document is always named
# by its file name, which no other document has, and never as the active document, which may be
# one the person switched to. Word may be theirs and in use, so it is never quit, and the macro
# setting goes back to what it was. Macros go off only where this Word allows it, hence the try.
# Word can refuse to close a document just after saving it (error -1708), so closing is tried
# again; one it never closes doesn't fail an export whose PDF is written.
MAC_WORD_SCRIPT = """\
on run argv
    set docxPath to item 1 of argv
    set pdfPath to item 2 of argv
    set docName to my fileName(docxPath)
    set oldSecurity to missing value
    set problem to missing value
    set problemNumber to 0
    try
        with timeout of 90 seconds
            tell application id "com.microsoft.Word"
                try
                    set oldSecurity to automation security
                    set automation security to msoAutomationSecurityForceDisable
                end try
                try
                    set display alerts to alerts none
                end try
                open file name docxPath confirm conversions false read only true ¬
                    add to recent files false
                save as document docName file name pdfPath file format format PDF ¬
                    add to recent files false
            end tell
        end timeout
    on error errorText number errorNumber
        set problem to errorText
        set problemNumber to errorNumber
    end try
    my closeDocument({docName, my fileName(pdfPath)})
    try
        with timeout of 5 seconds
            tell application id "com.microsoft.Word"
                set display alerts to alerts all
                if oldSecurity is not missing value then set automation security to oldSecurity
            end tell
        end timeout
    end try
    if problem is not missing value then error problem number problemNumber
end run

on fileName(filePath)
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to "/"
    set lastPart to last text item of filePath
    set AppleScript's text item delimiters to oldDelimiters
    return lastPart
end fileName

on closeDocument(docNames)
    repeat 3 times
        repeat with nameItem in docNames
            set docName to contents of nameItem
            try
                with timeout of 3 seconds
                    tell application id "com.microsoft.Word"
                        close document docName saving no
                    end tell
                end timeout
                return
            end try
        end repeat
        delay 1
    end repeat
end closeDocument
"""


def _mac_word_places() -> list[Path]:
    name = "Microsoft Word.app"
    return [Path("/Applications") / name, Path.home() / "Applications" / name]


def _mac_word() -> bool:
    """Whether Word for Mac is installed."""
    return MACOS and any(place.is_dir() for place in _mac_word_places())


def _word_on_mac(docx: Path, out: Path) -> Path:
    """Export with Word for Mac. Its sandbox opens and writes files without asking only in its
    own container, so the export happens in a folder made there and removed afterwards.

    macOS asks the person before one app controls another or reads another's container, and
    holds the caller until they answer. So everything that touches the container is a command
    _run can time out, and a prompt nobody answers is an ExportError. Word itself is left
    running then: it is one app for the person's documents too."""
    if not _mac_word():
        raise Unavailable("Word isn't installed")
    name = f"job-pipeline-{uuid.uuid4().hex}"
    work = Path.home() / "Library" / "Containers" / "com.microsoft.Word" / "Data" / name
    copy, made = work / f"{name}.docx", work / f"{name}.pdf"
    pdf = out / f"{docx.stem}.pdf"
    _run(["/bin/mkdir", "-m", "700", str(work)],
         "Making a folder where Word can work (has Word been opened once?)")  # fmt: skip
    try:
        _run(["/bin/cp", str(docx), str(copy)], "Copying the document to Word's folder")
        _run(["/usr/bin/osascript", "-e", MAC_WORD_SCRIPT, str(copy), str(made)], "Word",
             reason=_word_message)  # fmt: skip
        _run(["/bin/cp", str(made), str(pdf)], "Copying Word's PDF")
    finally:
        try:
            subprocess.run(
                ["/bin/rm", "-rf", str(work)],
                capture_output=True, timeout=30, env=service_tokens.without(os.environ),
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError):
            pass
    return pdf


def word(docx: Path, out: Path) -> Path:
    """Export with Microsoft Word, on macOS (_word_on_mac) or Windows. On Windows a Word that
    hangs past EXPORT_WAIT is ended by PID: it isn't in PowerShell's process tree, so ending
    PowerShell can't end it."""
    if not WINDOWS:
        return _word_on_mac(docx, out)
    shell = _word_shell()
    if not shell:
        raise Unavailable("Word export needs PowerShell")
    pdf = out / f"{docx.stem}.pdf"
    pidfile = out / "word.pid"
    env = {
        **os.environ,
        "JOB_PIPELINE_DOCX": str(docx),
        "JOB_PIPELINE_PDF": str(pdf),
        "JOB_PIPELINE_PIDFILE": str(pidfile),
    }
    script = base64.b64encode(WORD_SCRIPT.encode("utf-16-le")).decode("ascii")
    _run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
          "-EncodedCommand", script], "Word", env, lambda: _end_word(pidfile),
          _word_message)  # fmt: skip
    if not pdf.is_file():
        raise ExportError("Word wrote no PDF (is it installed?)")
    return pdf


# Tried in order; tests replace it (see tests/conftest.py) so none ever runs.
EXPORTERS: dict[str, Exporter] = {"LibreOffice": libreoffice, "Word": word}
# How each real exporter says, without rendering anything, whether it could run here. Word
# may still turn out not to be installed: its export then fails with an ExportError.
INSTALLED: dict[Exporter, Callable[[], bool]] = {
    libreoffice: lambda: _soffice() is not None,
    word: lambda: _word_shell() is not None or _mac_word(),
}


def available(exporters: Mapping[str, Exporter] | None = None) -> bool:
    """Whether any exporter could render here (an exporter with no check, a stand-in, can)."""
    exporters = EXPORTERS if exporters is None else exporters
    return any(INSTALLED.get(export, lambda: True)() for export in exporters.values())


def pdf_pages(pdf: Path) -> int:
    try:
        return len(PdfReader(pdf).pages)
    except (PyPdfError, OSError, ValueError, KeyError, TypeError) as e:
        raise ExportError(f"{pdf.name} isn't a readable PDF ({e})") from None


def _spots(pdf: Path) -> tuple[list[tuple[float, float]], float, float] | None:
    """Each piece of text on the last page as its baseline and height, and the page's bottom and
    top, all in points. None for a page with no text, or one that can't be read."""
    spots: list[tuple[float, float]] = []

    def visit(text, cm, tm, _font, size):
        if text.strip():
            baseline = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            spots.append((baseline, abs(size * (tm[2] * cm[1] + tm[3] * cm[3]))))

    try:
        page = PdfReader(pdf).pages[-1]
        page.extract_text(visitor_text=visit)
        bottom, top = float(page.mediabox.bottom), float(page.mediabox.top)
    except Exception:  # pypdf raises many kinds on odd content, and this is only a measure
        return None
    return (spots, bottom, top) if spots else None


def pdf_space(pdf: Path, margin: float | None = None) -> float | None:
    """The inches left empty between the last page's lowest text and its bottom margin (in inches;
    when not given, taken to be as deep as the top one, from 0.5 to 1 inch). None for a page with
    no text, or one that can't be measured: the page count still stands."""
    if (found := _spots(pdf)) is None:
        return None
    spots, bottom, top = found
    if margin is None:
        margin = min(max(top - max(y + height for y, height in spots), 36), 72) / 72
    return max(0.0, (min(y for y, _ in spots) - bottom) / 72 - margin)


def pdf_lines(pdf: Path) -> int | None:
    """The printed lines on the last page: its baselines, those within 3 points taken as one."""
    if (found := _spots(pdf)) is None:
        return None
    lines, last = 0, None
    for y in sorted(y for y, _ in found[0]):
        if last is None or y - last > 3:
            lines, last = lines + 1, y
    return lines


def count(docx: Path, exporters: Mapping[str, Exporter] | None = None) -> Rendered:
    """docx's page count, from the first exporter that renders a copy of it. Unavailable when
    none is installed; ExportError, with each one's reason, when every installed one fails."""
    return render(docx, None, exporters)


def render(
    docx: Path, keep: Path | None, exporters: Mapping[str, Exporter] | None = None
) -> Rendered:
    """Render a copy of docx with the first exporter that can, as count does, and copy its
    PDF to keep (when given) before its temp folder goes. Nothing is written to keep when
    no exporter renders it."""
    exporters = EXPORTERS if exporters is None else exporters
    failed = []
    for name, export in exporters.items():
        with tempfile.TemporaryDirectory(
            prefix="job-pipeline-pdf-", ignore_cleanup_errors=True
        ) as tmp:
            work = Path(tmp)
            copy = work / COPY
            shutil.copyfile(docx, copy)
            out = work / "out"
            out.mkdir()
            try:
                pdf = export(copy, out)
                sides = margins.read(copy)
                rendered = Rendered(
                    pdf_pages(pdf), name, pdf_space(pdf, sides and sides[1]), pdf_lines(pdf),
                    unmatched_fonts(copy) if export is libreoffice else (),
                )  # fmt: skip
                if keep is not None:
                    shutil.copyfile(pdf, keep)
                return rendered
            except Unavailable:
                continue
            except ExportError as e:
                failed.append(f"{name}: {e}")
    if failed:
        raise ExportError("; ".join(failed))
    raise Unavailable("no PDF exporter found: install LibreOffice (or, on Windows or macOS, Word)")
